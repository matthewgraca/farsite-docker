"""Offline tests for tools/realdata_ignition.py + the polygon ignition preflight.

A synthetic v5 product (fires.csv, samples.csv, samples/<fire_id>.npz) stands in
for the real dataset mount: 3 frames on a 135x135 window, frame 1 = 4 burned
cells, frame 2 = 12. The preflight exercises the repo's real Palisades LCP.
"""

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
import rasterio
import shapefile
from pyproj import CRS, Transformer
from rasterio.transform import Affine
from shapely import transform as shp_transform
from shapely.geometry import box, mapping

from calfire_ignition import _attrs_for, write_polygon_shp
from orchestrate import _NB_FUEL_MODELS, ensure_polygon_ignition_burnable
import realdata_ignition as rdi
from realdata_ignition import WIN, main

DATA = Path(__file__).resolve().parent.parent / "data"
FIRE_ID = "V5_2025_2025_1"
LAT0, LON0 = 34.0, -118.0

# frame 1 = rows 10-11 / cols 10-11, frame 2 = rows 10-13 / cols 10-12
# (X row 0 is the SOUTH edge, so these hand-computed bboxes sit north of lat0)
FRAME1_BBOX = (-117.9715, 34.0285, -117.9655, 34.0345)
FRAME2_BBOX = (-117.9715, 34.0285, -117.9625, 34.0405)


def write_product(tmp_path):
    """Synthetic v5 root with 3 12-hourly frames."""
    root = tmp_path / "v5"
    (root / "samples").mkdir(parents=True)
    pd.DataFrame([{
        "fire_id": FIRE_ID, "name": "Palisades",
        "incident_number": "2025-CALFD-000001", "state": "CA",
        "county": "Los Angeles", "centroid_lat": LAT0, "centroid_lon": LON0,
        "area_acres_feds": 1234.5, "fire_cause": "Human",
    }]).to_csv(root / "fires.csv", index=False)
    t0 = datetime(2025, 1, 1)
    pd.DataFrame([{
        "sample_index": step, "fire_id": FIRE_ID, "step": step,
        "t_input": (t0 + timedelta(hours=12 * step)).isoformat(sep=" "),
        "t_label": (t0 + timedelta(hours=12 * (step + 1))).isoformat(sep=" "),
        "row0": 0, "col0": 0, "lat0": LAT0, "lon0": LON0,
    } for step in range(3)]).to_csv(root / "samples.csv", index=False)
    X = np.zeros((3, WIN, WIN, 55), dtype="float32")
    X[1, 10:12, 10:12, 0] = 1.0
    X[2, 10:14, 10:13, 0] = 1.0
    np.savez(root / "samples" / f"{FIRE_ID}.npz", X=X,
             y=np.zeros((3, WIN, WIN), dtype="float32"))
    return root


def run_cli(root, out, *extra):
    return main(["--real-data", str(root), "--fire-name", "Palisades",
                 "--year", "2025", "--row-timezone", "UTC",
                 "--crs", "EPSG:4326", "--out-dir", str(out), *extra])


def read_shp(path):
    with shapefile.Reader(str(path)) as r:
        return r.shapeType, r.numRecords, tuple(r.shape(0).bbox)


def test_frame_polygons_and_fire_json(tmp_path):
    root = write_product(tmp_path)
    out = tmp_path / "out"
    assert run_cli(root, out, "--start-step", "1", "--hours", "12") == 0

    fj = json.loads((out / "fire.json").read_text())
    rd = fj["realdata"]
    assert rd["fire_id"] == FIRE_ID
    assert rd["start_step"] == 1 and rd["end_step"] == 2
    assert rd["ignition_cells"] == 4 and rd["reference_cells"] == 12
    assert fj["alarm_date"] == "2025-01-01T12:00:00+00:00"
    assert fj["cont_date"] == "2025-01-02T00:00:00+00:00"
    assert fj["name"] == "Palisades" and fj["year"] == 2025
    assert fj["reference_source"] == "v5 real data (NASA FEDS/VIIRS)"

    # the anchor is an interior point of the ignition polygon
    assert FRAME1_BBOX[1] < fj["lat"] < FRAME1_BBOX[3]
    assert FRAME1_BBOX[0] < fj["lon"] < FRAME1_BBOX[2]

    shape_type, records, bbox = read_shp(out / "ignition.shp")
    assert shape_type == shapefile.POLYGON and records == 1
    assert bbox == pytest.approx(FRAME1_BBOX, abs=1e-9)
    shape_type, records, bbox = read_shp(out / "reference_perimeter.shp")
    assert shape_type == shapefile.POLYGON and records == 1
    assert bbox == pytest.approx(FRAME2_BBOX, abs=1e-9)

    # .prj stays WKT1_GDAL (runfarsite's embedded GDAL rejects WKT2)
    assert (out / "ignition.prj").read_text().startswith("GEOGCS[")


def test_calfire_reference_replaces_v5_end_frame(tmp_path, monkeypatch):
    """--reference-source calfire keeps the v5 ignition polygon but replaces
    reference_perimeter with the CAL FIRE FRAP final perimeter."""
    root = write_product(tmp_path)
    out = tmp_path / "out"
    calfire_geom = box(-117.990, 34.000, -117.950, 34.050)
    cref = {
        "geometry": mapping(calfire_geom),
        "fire_name": "PALISADES", "year": 2025,
        "alarm_date": datetime(2025, 1, 7, tzinfo=timezone.utc),
        "cont_date": datetime(2025, 1, 31, tzinfo=timezone.utc),
        "gis_acres": 23448.88, "cause": "Human", "agency": "CAL FIRE",
        "unit_id": "LAC", "inc_num": "00000738", "irwin_id": None,
    }
    monkeypatch.setattr(rdi, "calfire_list_fires",
                        lambda name, year: [cref])

    assert run_cli(root, out, "--start-step", "1", "--hours", "12",
                   "--reference-source", "calfire") == 0

    fj = json.loads((out / "fire.json").read_text())
    assert fj["reference_source"] == "CAL FIRE FRAP"
    assert fj["realdata"]["reference_cells"] is None
    assert fj["calfire"]["gis_acres"] == 23448.88
    assert fj["calfire"]["cont_date"] == "2025-01-31T00:00:00+00:00"

    _, _, ign_bbox = read_shp(out / "ignition.shp")
    assert ign_bbox == pytest.approx(FRAME1_BBOX, abs=1e-9)
    _, _, ref_bbox = read_shp(out / "reference_perimeter.shp")
    assert ref_bbox == pytest.approx(calfire_geom.bounds, abs=1e-9)
    with shapefile.Reader(str(out / "reference_perimeter.shp")) as r:
        assert r.record(0)["Acres"] == pytest.approx(23448.88)


@pytest.mark.parametrize("extra", [
    (),                                   # --start-step is required
    ("--start-step", "1", "--hours", "6"),    # not a multiple of 12
    ("--start-step", "1", "--hours", "24"),   # reads past the last frame
    ("--start-step", "0", "--hours", "12"),   # frame 0 has no burned cells
])
def test_bad_selection_exits_2(tmp_path, extra):
    root = write_product(tmp_path)
    with pytest.raises(SystemExit) as exc:
        run_cli(root, tmp_path / "out", *extra)
    assert exc.value.code == 2


def cell_polygon(ds, row, col):
    """Shapely box over one raster cell, in the raster's CRS."""
    t = ds.transform
    xs = (t.c + col * t.a, t.c + (col + 1) * t.a)
    ys = (t.f + row * t.e, t.f + (row + 1) * t.e)
    return box(min(xs), min(ys), max(xs), max(ys))


def to_wgs84(geom, crs):
    tr = Transformer.from_crs(crs, "EPSG:4326", always_xy=True)
    return shp_transform(geom, lambda xy: np.column_stack(
        tr.transform(xy[:, 0], xy[:, 1])))


def attrs_record():
    return _attrs_for({"fire_name": "Test", "year": 2025, "cause": None,
                       "gis_acres": None,
                       "alarm_date": datetime(2025, 1, 1, tzinfo=timezone.utc),
                       "cont_date": datetime(2025, 1, 2, tzinfo=timezone.utc)},
                      0.0, 0.0)


def test_polygon_preflight_counts_burnable_cells_without_writing(tmp_path):
    lcp = DATA / "palisades.tif"
    with rasterio.open(lcp) as ds:
        fuel = ds.read(4)
        ok = ~np.isin(fuel, list(_NB_FUEL_MODELS)) & (fuel != ds.nodata)
        row, col = (int(v) for v in np.argwhere(ok)[0])
        geom = to_wgs84(cell_polygon(ds, row, col), ds.crs)
        lcp_crs = CRS.from_user_input(ds.crs)

    out = tmp_path / "ign"
    out.mkdir()
    write_polygon_shp(out, mapping(geom), attrs_record(), lcp_crs, base="ignition")
    before = {p.name: p.read_bytes() for p in out.iterdir()}

    rec = ensure_polygon_ignition_burnable(lcp, out / "ignition.shp",
                                           out / "fire.json")
    assert rec["burnable"] is True
    assert rec["cells"] >= 1 and rec["burnable_cells"] >= 1
    # a polygon seed is never moved or rewritten
    assert {p.name: p.read_bytes() for p in out.iterdir()} == before


def test_polygon_preflight_dies_on_non_burnable_frame(tmp_path):
    lcp = tmp_path / "lcp.tif"
    prof = dict(driver="GTiff", height=5, width=5, count=4, dtype="int16",
                crs="EPSG:5070", transform=Affine(30, 0, 0, 0, -30, 150),
                nodata=-9999)
    with rasterio.open(lcp, "w", **prof) as ds:
        ds.write(np.zeros((5, 5), dtype="int16"), 1)
        ds.write(np.full((5, 5), 91, dtype="int16"), 4)   # NB1 everywhere
        geom = to_wgs84(cell_polygon(ds, 2, 2), ds.crs)

    out = tmp_path / "ign"
    out.mkdir()
    write_polygon_shp(out, mapping(geom), attrs_record(), CRS.from_epsg(5070),
                      base="ignition")
    with pytest.raises(SystemExit) as exc:
        ensure_polygon_ignition_burnable(lcp, out / "ignition.shp",
                                         out / "fire.json")
    assert exc.value.code == 2
