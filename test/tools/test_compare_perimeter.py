"""Offline tests for tools/compare_perimeter.py.

Covers shapefile loading (polygon vs closed-ring polyline, holes, multipart),
the all-records final-perimeter union (+ elapsed metadata and barrier
exclusion), the metric CRS rule (sim CRS, UTM derivation for geographic sims),
and the IoU metric.
No network and no fixtures: pyshp writes the synthetic shapefiles into
tmp_path, mirroring test_runroot_to_atm.py.
"""

import re

import pyproj
import pytest
import shapefile
from shapely.geometry import Point, Polygon
from shapely.ops import unary_union

from compare_perimeter import (_geometry_path, compare, compute,
                               load_final_perimeters, load_ignition,
                               load_polygons, main, plot_overlay)

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")


def close(pts):
    """Close an open vertex list into a FARSITE-style ring."""
    return pts + [pts[0]] if pts[0] != pts[-1] else pts


def write(base_path, shp_type, crs, fields, rings_per_record, records):
    """Write `records` shapes (one list of rings per record) + the .prj
    companion, mirroring calfire_ignition's writer pattern."""
    base_path.parent.mkdir(parents=True, exist_ok=True)
    w = shapefile.Writer(str(base_path), shapeType=shp_type)
    for name, typ, size, dec in fields:
        w.field(name, typ, size, dec)
    for rings, rec in zip(rings_per_record, records):
        if shp_type in (shapefile.POLYLINE, shapefile.POLYLINEZ):
            w.line(rings)
        else:
            w.poly(rings)
        w.record(*rec)
    w.close()
    base_path.with_suffix(".prj").write_text(crs.to_wkt())
    return base_path


def sim_fields():
    """FARSITE-family dbf layout (Fire_Type ... Elapsed_Mi)."""
    return [("Fire_Type", "C", 40, 0), ("Month", "N", 4, 0),
            ("Day", "N", 4, 0), ("Hour", "N", 4, 0), ("Elapsed_Mi", "N", 12, 0)]


def test_iou_known_value():
    A = Polygon([(0, 0), (2, 0), (2, 2), (0, 2)])
    B = Polygon([(1, 0), (3, 0), (3, 2), (1, 2)])   # 1 unit shift right
    assert compute("iou", A, B) == pytest.approx(1 / 3)


def test_sim_metric_crs_used(tmp_path):
    # projected sim CRS stays as-is; the geographic reference is reprojected
    sim = write(tmp_path / "sims" / "palisades_Perimeters.shp",
                shapefile.POLYLINE, pyproj.CRS.from_epsg(3857), sim_fields(),
                [[close([(-5000, -5000), (5000, -5000), (5000, 5000),
                         (-5000, 5000)])]],
                [("pal", 1, 1, 1, 4800)])
    ref = write(tmp_path / "refs" / "reference_perimeter.shp",
                shapefile.POLYGON, pyproj.CRS.from_epsg(4326),
                [("Name", "C", 12, 0)],
                [[close([(-0.0449, -0.0449), (0.0449, -0.0449),
                         (0.0449, 0.0449), (-0.0449, 0.0449)])]],
                [("pal",)])
    result = compare(sim, ref)
    assert result["metric_crs"] == 3857
    assert 0.0 < result["iou"] <= 1.0


def test_geographic_sim_crs_derives_utm(tmp_path):
    lon, lat = -118.55, 34.07   # Palisades area; UTM 11N, north
    ring = close([(lon - 0.005, lat - 0.005), (lon + 0.005, lat - 0.005),
                  (lon + 0.005, lat + 0.005), (lon - 0.005, lat + 0.005)])
    sim = write(tmp_path / "sims" / "sim_Perimeters.shp",
                shapefile.POLYLINE, pyproj.CRS.from_epsg(4326), sim_fields(),
                [[ring]], [("p", 1, 1, 1, 60)])
    ref = write(tmp_path / "refs" / "reference_perimeter.shp",
                shapefile.POLYGON, pyproj.CRS.from_epsg(4326),
                [("Name", "C", 12, 0)], [[ring]], [("r",)])
    result = compare(sim, ref)
    assert result["metric_crs"] == 32611


def test_load_final_perimeters_unions_all_records(tmp_path):
    path = write(tmp_path / "sim" / "x_Perimeters.shp", shapefile.POLYLINE,
                 pyproj.CRS.from_epsg(32611), sim_fields(),
                 [[close([(0, 0), (10, 0), (10, 10), (0, 10)])],
                  [close([(20, 0), (30, 0), (30, 10), (20, 10)])],
                  [close([(0, 20), (10, 20), (10, 30), (0, 30)])]],
                 [("p", 1, 1, 1, 60), ("p", 1, 1, 1, 60),
                  ("p", 1, 1, 1, 4800)])
    geoms, meta = load_final_perimeters(path)
    assert meta["field"] == "Elapsed_Mi"     # original casing is preserved
    assert meta["records"] == 3
    assert meta["elapsed"] == 4800
    assert len(geoms) == 3
    assert unary_union(geoms).area == pytest.approx(300.0)


def test_load_final_perimeters_without_elapsed_field(tmp_path):
    fields = [("Fire_Type", "C", 40, 0), ("Month", "N", 4, 0),
              ("Day", "N", 4, 0), ("Hour", "N", 4, 0)]     # no *elapsed*/time
    rings = [[close([(0, 0), (20, 0), (20, 20), (0, 20)])],
             [close([(0, 0), (10, 0), (10, 10), (0, 10)])]]
    path = write(tmp_path / "sim" / "x_Perimeters.shp", shapefile.POLYLINE,
                 pyproj.CRS.from_epsg(32611), fields, rings,
                 [("Expanding Fire", 1, 1, 1), ("Enclave Fire", 1, 1, 1)])
    geoms, meta = load_final_perimeters(path)
    assert meta["field"] is None
    assert meta["elapsed"] is None
    assert len(geoms) == 2                       # all records kept


def test_load_final_perimeters_excludes_barriers(tmp_path):
    rings = [[close([(0, 0), (10, 0), (10, 10), (0, 10)])],
             [close([(20, 0), (30, 0), (30, 10), (20, 10)])]]
    path = write(tmp_path / "sim" / "x_Perimeters.shp", shapefile.POLYLINE,
                 pyproj.CRS.from_epsg(32611), sim_fields(), rings,
                 [("Expanding Fire", 1, 1, 1, 60),
                  ("Barrier", 1, 1, 1, 60)])
    geoms, _ = load_final_perimeters(path)
    assert len(geoms) == 1
    assert geoms[0].area == pytest.approx(100.0)


def test_polygon_vs_polyline_rings_equal_area(tmp_path):
    ring = close([(0, 0), (40, 0), (40, 30), (20, 30), (20, 10), (0, 10)])
    fields = [("Elapsed_Mi", "N", 12, 0)]
    p1 = write(tmp_path / "a" / "a.shp", shapefile.POLYGON,
               pyproj.CRS.from_epsg(32611), fields, [[ring]], [(4800,)])
    p2 = write(tmp_path / "b" / "b.shp", shapefile.POLYLINE,
               pyproj.CRS.from_epsg(32611), fields, [[ring]], [(4800,)])
    (g1, _), (g2, _) = load_polygons(p1), load_polygons(p2)
    assert g1[0].area == pytest.approx(g2[0].area)
    assert g1[0].area == pytest.approx(800.0)   # 40x30 minus 20x20 notch


def test_interior_ring_becomes_hole(tmp_path):
    outer = close([(0, 0), (40, 0), (40, 40), (0, 40)])
    inner = close([(10, 10), (30, 10), (30, 30), (10, 30)])
    path = write(tmp_path / "h" / "h.shp", shapefile.POLYGON,
                 pyproj.CRS.from_epsg(32611), [("Elapsed_Mi", "N", 12, 0)],
                 [[outer, inner]], [(4800,)])
    geoms, _ = load_polygons(path)
    assert len(geoms) == 1
    g = geoms[0]
    assert len(g.interiors) == 1
    assert g.area == pytest.approx(1600.0 - 400.0)
    assert Polygon(g.interiors[0]).area == pytest.approx(400.0)


def _write_point(base_path, crs, x, y):
    """A single-point POINT shapefile + .prj (ignition-seed pattern)."""
    base_path.parent.mkdir(parents=True, exist_ok=True)
    w = shapefile.Writer(str(base_path), shapeType=shapefile.POINT)
    w.field("NAME", "C", 40)
    w.record("seed")
    w.point(x, y)
    w.close()
    base_path.with_suffix(".prj").write_text(crs.to_wkt())
    return base_path


def test_load_ignition_point(tmp_path):
    crs = pyproj.CRS.from_epsg(32611)
    p = _write_point(tmp_path / "ignition.shp", crs, 353000.0, 3772000.0)
    pt, got = load_ignition(p)
    assert isinstance(pt, Point)
    assert pt.coords[0] == pytest.approx((353000.0, 3772000.0))
    assert got.to_epsg() == 32611


def test_load_ignition_polygon(tmp_path):
    crs = pyproj.CRS.from_epsg(5070)
    ring = close([(0, 0), (40, 0), (40, 30), (0, 30)])
    p = write(tmp_path / "ignition.shp", shapefile.POLYGON, crs,
              [("N", "C", 20, 0)], [[ring]], [("x",)])
    geom, got = load_ignition(p)
    assert geom.geom_type in ("Polygon", "MultiPolygon")
    assert geom.area == pytest.approx(1200.0)
    assert got.to_epsg() == 5070


def test_plot_overlay_with_ignition_marker(tmp_path):
    ref = Polygon([(0, 0), (10, 0), (10, 10), (0, 10)])
    sim = Polygon([(2, 2), (12, 2), (12, 12), (2, 12)])
    out = tmp_path / "overlay.png"
    plot_overlay({"iou": 0.25}, (ref, sim), None, out,
                 "PALISADES — IoU = 0.250", ignition=Point(5, 5))
    assert out.is_file()
    assert out.stat().st_size > 0


def test_geometry_path_closes_every_ring():
    """The unfilled ignition outline is stroked from the path; each outer/hole
    ring must end in CLOSEPOLY or the last edge is left open."""
    from matplotlib.path import Path as MplPath

    poly = Polygon([(0, 0), (10, 0), (10, 10), (0, 10)],
                   [[(2, 2), (4, 2), (4, 4), (2, 4)]])
    path = _geometry_path(poly, 0.0, 0.0)
    starts = [i for i, c in enumerate(path.codes) if c == MplPath.MOVETO]
    assert len(starts) == 2                  # exterior + hole
    for n, start in enumerate(starts):
        end = starts[n + 1] if n + 1 < len(starts) else len(path.codes)
        assert path.codes[end - 1] == MplPath.CLOSEPOLY
        assert path.vertices[end - 1] == pytest.approx(path.vertices[start])


def test_plot_overlay_with_ignition_polygon(tmp_path):
    ref = Polygon([(0, 0), (10, 0), (10, 10), (0, 10)])
    sim = Polygon([(2, 2), (12, 2), (12, 12), (2, 12)])
    ign = Polygon([(4, 4), (6, 4), (6, 6), (4, 6)])
    out = tmp_path / "overlay.png"
    plot_overlay({"iou": 0.25}, (ref, sim), None, out,
                 "PALISADES — IoU = 0.250", ignition=ign)
    assert out.is_file()
    assert out.stat().st_size > 0


def _build_run_dir(tmp_path):
    """A minimal run dir: reference_perimeter.shp + fire.json + the FARSITE
    output file the tool derives from the fire name."""
    run = tmp_path / "Corral2024"
    ref = write(run / "reference_perimeter.shp", 5, pyproj.CRS.from_epsg(5070),
                [("N", "C", 20, 0)],
                [[[(0, 0), (100000, 0), (100000, 200000), (0, 200000), (0, 0)]]],
                [("x",)])
    write(run / "farsite-out" / "corral_Perimeters.shp", 5,
          pyproj.CRS.from_epsg(5070), [("N", "C", 20, 0)],
          [[[(5000, 5000), (95000, 5000), (95000, 195000), (5000, 195000),
             (5000, 5000)]]], [("x",)])
    write(run / "ignition.shp", shapefile.POLYGON, pyproj.CRS.from_epsg(5070),
          [("N", "C", 20, 0)],
          [[[(10000, 10000), (20000, 10000), (20000, 20000), (10000, 20000),
             (10000, 10000)]]], [("x",)])
    (run / "fire.json").write_text(
        '{"name": "Corral", "year": 2024, "lat": 37.6, "lon": -121.4}')
    return run, ref


def test_one_arg_run_dir_writes_results_dir(tmp_path):
    """The simplified invocation - just the working directory - must write
    RUN_DIR/results/result.json and RUN_DIR/results/overlay.png."""
    run, _ = _build_run_dir(tmp_path)
    rc = main([str(run), "--basemap", "none"])
    assert rc == 0
    assert (run / "results" / "result.json").is_file()
    assert (run / "results" / "overlay.png").is_file()
    assert (run / "results" / "overlay.png").stat().st_size > 0


def test_run_dir_alias_is_equivalent(tmp_path):
    run, _ = _build_run_dir(tmp_path)
    assert main(["--run-dir", str(run), "--basemap", "none"]) == 0
    assert (run / "results" / "result.json").is_file()


def test_plot_overlay_axis_labels_are_wgs84_degrees(monkeypatch, tmp_path):
    """Regression: overlay axes stay Web Mercator meters internally (the
    scene is shifted near the origin for exact Agg fills) but tick labels
    must be WGS84 lon/lat degrees, not bare meters - no geometry
    reprojection is involved."""
    import math
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    R = 6378137.0
    def xy(lon, lat):
        return (R * math.radians(lon),
                R * math.log(math.tan(math.pi / 4 + math.radians(lat) / 2)))
    def box(lon0, lat0, lon1, lat1):
        return Polygon([xy(lon0, lat0), xy(lon1, lat0),
                        xy(lon1, lat1), xy(lon0, lat1)])

    ref = box(-118.90, 34.62, -118.76, 34.81)   # ~ POST 2024 LAC AOI
    sim = box(-118.87, 34.66, -118.76, 34.78)
    state = {}
    orig = plt.subplots
    def fake_subplots(*a, **k):
        fig, ax = orig(*a, **k)
        state["ax"] = ax
        return fig, ax
    monkeypatch.setattr(plt, "subplots", fake_subplots)
    plot_overlay({"iou": 0.5}, (ref, sim), None, tmp_path / "o.png", "t")

    ax = state["ax"]
    xf, yf = ax.xaxis.get_major_formatter(), ax.yaxis.get_major_formatter()
    def degs(formatter, ticks):
        return [float(re.sub(r"[^\d.\-]", "", formatter(v, 0))) for v in ticks]
    xs = degs(xf, ax.get_xticks())
    ys = degs(yf, ax.get_yticks())
    assert xs and all(-119.0 < x < -118.5 for x in xs)   # real CA longitudes
    assert ys and all(34.4 < y < 34.9 for y in ys)       # real CA latitudes
    # the axis limits are set (near-origin scene, abs relabel), so ticks must
    # actually spread across the AOI - >1 distinct value (regression: dropped
    # set_xlim/set_ylim collapsed the whole axis onto a single coordinate)
    assert len(set(xs)) > 1 and max(xs) - min(xs) > 0.05
    assert len(set(ys)) > 1 and max(ys) - min(ys) > 0.05
