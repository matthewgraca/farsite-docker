#!/usr/bin/env python3
"""realdata_ignition - v5 real-data frame -> FARSITE ignition + reference shapes.

The v5 product (`<root>/fires.csv`, `<root>/samples.csv`,
`<root>/samples/<fire_id>.npz`) stores one fire as 12 h frames on a 135x135
window: `X[n, 135, 135, 55]` inputs (channel 0 = burned mask) and
`y[n, 135, 135]` labels. This tool turns one frame into the same three
artifacts `calfire_ignition.py` produces:

  ignition.*             the selected start frame's burned cells as one
                         multipart POLYGON - the FARSITE_IGNITION_FILE seed.
                         FARSITE ignites every cell the polygon covers, so the
                         seed is the observed state at `t_input`, not a point.
  reference_perimeter.*  the end frame's burned cells by default, or the
                         CAL FIRE FRAP final perimeter with
                         `--reference-source calfire`, for compare_perimeter.
  fire.json              name/year, UTC alarm/cont dates, the lat/lon anchor
                         (weather/elevation), and a `realdata` audit block.

`samples.csv` timestamps are fire-local wall clock; `--row-timezone` (or a
timezonefinder lookup on the fire centroid) converts them to UTC.

The run window is explicit: `--start-step` picks the frame whose observed burn
becomes the ignition, `--hours` (optional) picks how far the reference frame
sits ahead. No "first real frame" heuristic and no pre-start burn subtraction -
the start frame is the full ignition polygon by design.
"""

import argparse
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

# Sibling import first: it neutralizes PROJ_LIB/PROJ_DATA before pyproj snapshots
# the data dir, and contributes the shared shapefile/fire.json writers.
from calfire_ignition import (_attrs_for, die, write_polygon_shp,
                              list_fires as calfire_list_fires,
                              select_fire as calfire_select_fire)

import numpy as np
import pandas as pd
import pyproj
from shapely.geometry import mapping, shape
from shapely.ops import unary_union

CELL_DEG = 0.003   # v5 cell size in degrees (product.py: CELL_DEG)
WIN = 135          # v5 window width/height in cells


# ---------------------------------------------------------------------------
# fire selection (fires.csv)
# ---------------------------------------------------------------------------
def _inc_tail(v):
    """Trailing six incident-number digits: 'LDF 00000738' == '2025-CALFD-000738'."""
    digits = "".join(ch for ch in str(v) if ch.isdigit())
    return digits[-6:]


def _opt(v):
    """pandas NaN/None -> None, so dBASE/fire.json get empty instead of 'nan'."""
    return None if v is None or pd.isna(v) else v


def select_fire(fires, fire_id, fire_name, year, inc):
    """The single fires.csv row matching the CLI selection (dies on 0 or >1)."""
    if fire_id:
        sel = fires[fires["fire_id"].astype(str) == str(fire_id)]
        how = f"--fire-id {fire_id}"
    else:
        if not fire_name or year is None:
            die("--fire-name and --year are required unless --fire-id is given")
        # V5_<year>_<year>_<feds_id>: the fire year is field 1 (product.py)
        years = pd.to_numeric(
            fires["fire_id"].astype(str).str.split("_").str[1], errors="coerce")
        sel = fires[(fires["name"].astype(str).str.lower() == fire_name.lower())
                    & (years == int(year))]
        how = f"--fire-name {fire_name!r} --year {int(year)}"
    if inc:
        tail = _inc_tail(inc)
        sel = sel[sel["incident_number"].astype(str).map(_inc_tail) == tail]
        how += f" --inc {inc!r}"
    if len(sel) != 1:
        rows = "\n".join(
            f"  {r['fire_id']}, {r['name']}, {r['incident_number']}, "
            f"{r['state']}, {r['county']}" for _, r in sel.iterrows())
        die(f"{len(sel)} fires matched {how}; need exactly one"
            + (f":\n{rows}" if rows else ""))
    return sel.iloc[0]


def _slug(name):
    return str(name).lower().replace(" ", "-")


def resolve_tz(fire, override):
    """IANA zone for the samples.csv local wall clock."""
    if override:
        return override
    try:
        from timezonefinder import TimezoneFinder
    except ImportError:
        die("--row-timezone required: timezonefinder is not installed")
    zi = TimezoneFinder().timezone_at(lat=float(fire["centroid_lat"]),
                                     lng=float(fire["centroid_lon"]))
    if not zi:
        die("timezonefinder found no zone for the fire centroid; "
            "pass --row-timezone")
    return zi


def row_utc(value, tz_name):
    """samples.csv local wall clock -> aware UTC."""
    dt = datetime.fromisoformat(str(value))
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc)
    return dt.replace(tzinfo=ZoneInfo(tz_name)).astimezone(timezone.utc)


# ---------------------------------------------------------------------------
# frame -> polygon
# ---------------------------------------------------------------------------
def frame_transform(row):
    """Cell-edge affine for one frame: lat0/lon0 are the SW cell's lower-left
    corner (product.py: lat = lat0 + (rr + 0.5) * cell), so the array origin is
    half a cell south/west of the stored corner."""
    from rasterio.transform import Affine
    return Affine(CELL_DEG, 0, float(row["lon0"]) - CELL_DEG / 2,
                  0, -CELL_DEG,
                  float(row["lat0"]) + (WIN - 0.5) * CELL_DEG)


def frame_polygon(mask, row, what):
    """Burned cells of one frame as a WGS84 shapely (Multi)Polygon."""
    from rasterio.features import shapes
    # X row 0 is the SOUTH edge; shapes() reads row 0 as the north edge.
    north_up = np.flipud(mask.astype("uint8"))
    polys = [shape(geom) for geom, v in shapes(
        north_up, mask=north_up, transform=frame_transform(row),
        connectivity=4) if v == 1]
    if not polys:
        die(f"{what}: no polygon could be built from the burned-cell mask")
    geom = unary_union(polys)
    if not geom.is_valid:
        geom = geom.buffer(0)
    if geom.is_empty:
        die(f"{what}: polygonization produced an empty geometry")
    return geom


def build_parser():
    p = argparse.ArgumentParser(
        prog="realdata_ignition.py",
        description="v5 real-data frame -> FARSITE ignition polygon, "
                    "reference-perimeter polygon, and fire.json.",
        epilog="Outputs land in --out-dir (default FireBehaviorModels/SampleData/"
               "<year>_<fire-slug>-realdata); run from the repo root.",
    )
    p.add_argument("--real-data", required=True,
                   help="v5 product root (contains fires.csv, samples.csv, samples/)")
    p.add_argument("--fire-name", default=None,
                   help="fire name from fires.csv (matched case-insensitively); "
                        "required unless --fire-id is given")
    p.add_argument("--year", type=int, default=None,
                   help="fire year (the <year> field of fire_id); required with "
                        "--fire-name")
    p.add_argument("--fire-id", default=None,
                   help="exact v5 fire_id, e.g. V5_2025_2025_187 (skips name/year)")
    p.add_argument("--inc", default=None,
                   help="disambiguate by incident number; only the trailing six "
                        "digits are compared ('LDF 00000738' == '2025-CALFD-000738')")
    p.add_argument("--start-step", type=int, required=True,
                   help="frame index whose observed burn becomes the ignition")
    p.add_argument("--hours", type=int, default=None,
                   help="v5 end-frame/cont_date lead in hours (positive multiple "
                        "of 12; default: the last frame of the fire)")
    p.add_argument("--reference-source", choices=("realdata", "calfire"),
                   default="realdata",
                   help="reference_perimeter source: the v5 end frame (default) "
                        "or the CAL FIRE FRAP final perimeter")
    p.add_argument("--calfire-index", type=int, default=None,
                   help="0-based FRAP candidate when --reference-source calfire "
                        "matches more than one record")
    p.add_argument("--row-timezone", default=None,
                   help="IANA zone of the samples.csv timestamps (default: derived "
                        "from the fires.csv centroid with timezonefinder)")
    p.add_argument("--lat", type=float, default=None,
                   help="manual anchor latitude (WGS84); give both --lat and --lon")
    p.add_argument("--lon", type=float, default=None,
                   help="manual anchor longitude (WGS84); see --lat")
    p.add_argument("--crs", default="EPSG:4326",
                   help="output CRS for both shapefiles (default EPSG:4326)")
    p.add_argument("--out-dir", default=None,
                   help="output directory (default FireBehaviorModels/SampleData/"
                        "<year>_<fire-slug>-realdata)")
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)

    if (args.lat is None) != (args.lon is None):
        die("give both --lat and --lon, or neither")
    if args.lat is not None and not (-90.0 <= args.lat <= 90.0):
        die(f"--lat {args.lat} out of range [-90, 90]")
    if args.lon is not None and not (-180.0 <= args.lon <= 180.0):
        die(f"--lon {args.lon} out of range [-180, 180]")
    if args.hours is not None and (args.hours <= 0 or args.hours % 12):
        die(f"--hours must be a positive multiple of 12, got {args.hours}")

    try:
        crs = pyproj.CRS.from_user_input(args.crs)
    except pyproj.exceptions.CRSError:
        die(f"cannot parse --crs {args.crs}")

    root = Path(args.real_data)
    fires_csv = root / "fires.csv"
    samples_csv = root / "samples.csv"
    for path in (fires_csv, samples_csv):
        if not path.is_file():
            die(f"not a v5 product root ({path} missing): {root}")

    fire = select_fire(pd.read_csv(fires_csv), args.fire_id, args.fire_name,
                       args.year, args.inc)
    fire_id = str(fire["fire_id"])
    year = int(args.year) if args.year is not None else int(fire_id.split("_")[1])
    npz = root / "samples" / f"{fire_id}.npz"
    if not npz.is_file():
        die(f"fire_id {fire_id} is in fires.csv but {npz} does not exist")

    X = np.load(npz)["X"]
    rows = pd.read_csv(samples_csv)
    rows = rows[rows["fire_id"].astype(str) == fire_id] \
        .sort_values("step").reset_index(drop=True)
    if len(rows) != len(X):
        die(f"samples.csv lists {len(rows)} steps for {fire_id} but "
            f"{npz.name} holds {len(X)} frames")

    start = args.start_step
    if not 0 <= start < len(X):
        die(f"--start-step {start} outside the available range 0..{len(X) - 1}")
    if args.hours is not None:
        end = start + args.hours // 12
        if end >= len(X):
            die(f"--hours {args.hours} from start_step {start} needs step {end}, "
                f"but {fire_id} has steps {start}..{len(X) - 1} only")
    else:
        end = len(X) - 1
    if end < start:
        die(f"reference step {end} precedes start step {start}")

    tz_name = resolve_tz(fire, args.row_timezone)
    start_utc = row_utc(rows.iloc[start]["t_input"], tz_name)
    end_utc = start_utc + timedelta(hours=args.hours) if args.hours is not None \
        else row_utc(rows.iloc[end]["t_label"], tz_name)
    if end_utc <= start_utc:
        die(f"reference time {end_utc:%Y-%m-%dT%H:%M}Z is not after start "
            f"{start_utc:%Y-%m-%dT%H:%M}Z")

    ign_mask = X[start, :, :, 0] > 0.5
    if not ign_mask.any():
        die(f"no burned cells at start_step {start} ({start_utc:%Y-%m-%dT%H:%M}Z); "
            f"choose a later --start-step")
    ign_geom = frame_polygon(ign_mask, rows.iloc[start],
                             f"start_step {start} ({start_utc:%Y-%m-%dT%H:%M}Z)")

    if args.reference_source == "calfire":
        cref = calfire_select_fire(
            calfire_list_fires(str(fire["name"]), year),
            str(fire["name"]), year, args.calfire_index)
        if not cref.get("geometry"):
            die(f"CAL FIRE FRAP has no perimeter geometry for "
                f"{cref['fire_name']} {cref['year']}")
        ref_geom = shape(cref["geometry"])
        if not ref_geom.is_valid:
            ref_geom = ref_geom.buffer(0)
        if ref_geom.is_empty:
            die(f"CAL FIRE FRAP perimeter for {cref['fire_name']} "
                f"{cref['year']} is empty")
        reference_cells = None
    else:
        cref = None
        ref_mask = X[end, :, :, 0] > 0.5
        if not ref_mask.any():
            die(f"no burned cells at end_step {end} ({end_utc:%Y-%m-%dT%H:%M}Z); "
                f"choose an earlier --hours or --start-step")
        ref_geom = frame_polygon(ref_mask, rows.iloc[end],
                                 f"end_step {end} ({end_utc:%Y-%m-%dT%H:%M}Z)")
        reference_cells = int(ref_mask.sum())

    if args.lat is not None:
        lat, lon = float(args.lat), float(args.lon)
        anchor_src = "manual --lat/--lon"
    else:
        pt = ign_geom.representative_point()
        lon, lat = float(pt.x), float(pt.y)
        anchor_src = "ignition polygon representative point"

    rec = {"fire_name": fire["name"], "year": year,
           "cause": _opt(fire.get("fire_cause")),
           "gis_acres": _opt(fire.get("area_acres_feds")),
           "alarm_date": start_utc, "cont_date": end_utc}
    attrs = _attrs_for(rec, lat, lon)
    ref_attrs = _attrs_for(cref, lat, lon) if cref is not None else attrs

    hours = int((end_utc - start_utc).total_seconds() // 3600)
    ignition_cells = int(ign_mask.sum())
    payload = {
        "name": str(fire["name"]),
        "year": year,
        "alarm_date": start_utc.isoformat(),
        "cont_date": end_utc.isoformat(),
        "lat": lat,
        "lon": lon,
        "crs": crs.to_epsg() if crs.to_epsg() is not None else crs.to_wkt(),
        "source": "v5 real data (NASA FEDS/VIIRS)",
        "reference_source": ("CAL FIRE FRAP" if cref is not None
                             else "v5 real data (NASA FEDS/VIIRS)"),
        "realdata": {
            "root": str(root),
            "fire_id": fire_id,
            "start_step": start,
            "end_step": end,
            "start_time_local": str(rows.iloc[start]["t_input"]),
            "timezone": tz_name,
            "start_utc": start_utc.isoformat(),
            "end_utc": end_utc.isoformat(),
            "hours": hours,
            "ignition_cells": ignition_cells,
            "reference_cells": reference_cells,
        },
    }
    if cref is not None:
        payload["calfire"] = {
            "fire_name": cref["fire_name"],
            "year": cref["year"],
            "alarm_date": (cref["alarm_date"].isoformat()
                           if cref["alarm_date"] else None),
            "cont_date": (cref["cont_date"].isoformat()
                          if cref["cont_date"] else None),
            "gis_acres": cref["gis_acres"],
            "cause": cref["cause"],
            "agency": cref["agency"],
            "unit_id": cref["unit_id"],
            "inc_num": cref["inc_num"],
            "irwin_id": cref["irwin_id"],
        }

    out_dir = Path(args.out_dir) if args.out_dir else \
        Path(f"FireBehaviorModels/SampleData/{year}_{_slug(fire['name'])}-realdata")
    out_dir.mkdir(parents=True, exist_ok=True)
    # shapefiles first: a failure here leaves no fire.json claiming artifacts
    write_polygon_shp(out_dir, mapping(ign_geom), attrs, crs, base="ignition")
    write_polygon_shp(out_dir, mapping(ref_geom), ref_attrs, crs,
                      base="reference_perimeter")
    with open(out_dir / "fire.json", "w") as f:
        json.dump(payload, f, indent=2, sort_keys=True)
        f.write("\n")

    print(f"fire_id {fire_id}  ({fire['name']}, {year})")
    print(f"start_step {start} -> end_step {end}  ({hours} h)")
    print(f"start {start_utc:%Y-%m-%dT%H:%M}Z  "
          f"({rows.iloc[start]['t_input']} {tz_name})")
    print(f"end {end_utc:%Y-%m-%dT%H:%M}Z")
    print(f"ignition_cells {ignition_cells}")
    if cref is not None:
        print(f"reference: CAL FIRE FRAP {cref['fire_name']} {cref['year']} "
              f"({cref['gis_acres']} acres)")
    else:
        print(f"reference_cells {reference_cells}")
    print(f"anchor: ({lat:.6f}, {lon:.6f})  [{anchor_src}]")
    print(f"crs: {crs.to_epsg() if crs.to_epsg() is not None else crs.to_wkt()}")
    print(f"output: {out_dir}")
    print(f"  {out_dir / 'ignition'}.shp/.shx/.dbf/.prj   (FARSITE_IGNITION_FILE seed)")
    print(f"  {out_dir / 'reference_perimeter'}.shp/.shx/.dbf/.prj   (reference footprint)")
    print(f"  {out_dir / 'fire.json'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
