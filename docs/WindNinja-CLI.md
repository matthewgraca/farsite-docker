# WindNinja CLI — Usage Guide

WindNinja computes terrain-resolved surface wind fields (speed + direction at a
specified height above ground) from coarse weather-model or point/domain inputs.
This guide covers the **command-line interface** (CLI) and associated
environment/library requirements. It was built from:

- The official WindNinja **4.0** CLI (`WindNinja_cli.exe`) from the WindNinja
  distribution — this guide documents that binary's option vocabulary.
- The `WindNinja 3.11.0` engine DLL shipped in this repository
  (`FireBehaviorModels/bin/WindNinjadll.dll`) — used only **embedded inside
  `runfarsite`** (FARSITE's `GRIDDED_WINDS_GENERATE`); it is not the CLI the
  orchestrator drives.
- The official WindNinja CLI instructions
  (`doc/CLI_instructions.pdf` in the windninja project).
- In-repo workflows that consume WindNinja output:
  `FireBehaviorModels/run2/` (a raw run), `FireBehaviorModels/atm/` and
  `FireBehaviorModels/SampleData/Palisades/` (generated grids/`.atm`/`.wxs`),
  and `tools/hrrr_to_wxs.py` / `tools/runroot_to_atm.py`.

Second companion guide: `FARSITE-CLI.md` (how FARSITE consumes WindNinja output).

---

## 1. What ships where

In **this** repository WindNinja is present **only as a shared library**:

| Artifact | Location | Purpose |
|---|---|---|
| `WindNinja_cli.exe` | official WindNinja 4.0 install (not in repo), e.g. `C:\WindNinja\WindNinja-4.0.0\bin\` | the CLI `orchestrate` drives via `[windninja] command` |
| `WindNinjadll.dll` | `FireBehaviorModels/bin/` | WindNinja 3.11.0 engine DLL (2026/06/25 build, SCM `fd9c3e50…`) — used only **embedded** inside `runfarsite` (`GRIDDED_WINDS_GENERATE`), not by the CLI |
| `date_time_zonespec.csv`, `tz_world.zip` | `FireBehaviorModels/bin/share/windninja-data/` | time-zone database WindNinja reads at startup |
| generated run | `FireBehaviorModels/run2/NINJAFOAM_palisades_15640_268/` | an OpenFOAM("NINJAFOAM") momentum-solver case WindNinja wrote (12-proc decompose, `simpleFoam`, `sample` → `postProcessing/surfaces`) |
| HRRR input tile | `FireBehaviorModels/run2/PASTCAST-GCP-HRRR-CONUS-3-KM-palisades/` | a packaged HRRR "pastcast" (from the GCP archive): zip of per-hour 3-km GeoTIFFs, 4 bands each (surface temp, U, V, cloud cover) — the field set WindNinja's HRRR downloader uses; a local wx-model forecast input to WindNinja |

The **standalone CLI executable** — `WindNinja_cli.exe` (Windows) — is **not**
in this repo; it ships in the official WindNinja distribution. The option
vocabulary documented below is **WindNinja 4.0** (the current CLI); check any
build with its own `--help` (a bare run dumps the option table). Ways to get a CLI:

- Official WindNinja installer/binaries: https://firelab.github.io/windninja/ (Windows: `bin/WindNinja_cli.exe`; Linux: build or binary release).
- The repo's `FireBehaviorModels/bin/WindNinjadll.dll` (3.11.0) is a **different, older** engine — it is only driven **embedded inside `runfarsite`** (FARSITE's `GRIDDED_WINDS_GENERATE`), see [§6](#6-embedded-use-from-farsite) and `FARSITE-CLI.md`. It is not a CLI and does not share 4.0's option table.
- Python wrapper used by some pipelines: `gagreene/WindNinja`.

On native Windows, `orchestrate` invokes the official `WindNinja_cli.exe`
directly via `[windninja] command` (e.g. `"C:\\...\\WindNinja_cli.exe"`, quoted
if the path has spaces); the `.cfg` it writes uses absolute native `C:\...`
paths and CRLF line endings — exactly what the CLI reads.

> Version check on the CLI: `WindNinja_cli --version` prints the version, SCM,
> and release date. The orchestrator's `[windninja] command` should target the
> **4.0** CLI you install; the repo's embedded `WindNinjadll.dll` reports
> `3.11.0` (used only by FARSITE's `GRIDDED_WINDS_GENERATE`).

## 2. Environment & library requirements

The standalone CLI (`WindNinja_cli.exe`) loads its own runtime DLL family from
the `bin` directory of its install (GDAL/proj stack, `libcurl.dll` for
model/elevation downloads, `boost_*` for option parsing, MSVC runtime, …); it
does **not** load the repo's `FireBehaviorModels/bin` DLLs — those belong to
the 3.11 engine embedded in `runfarsite`.

On Windows, WindNinja 4.0 locates its own data relative to the exe
(`<install>\share\windninja\`): `proj-data\data\proj.db` (layout 6),
`gdal-data\data\`, and the timezone files. Do **not** set `PROJ_LIB` or
`PROJ_DATA` to the repo's `FireBehaviorModels/bin/share/proj`: that `proj.db`
is layout 4 while the CLI's PROJ requires >=6, and `PROJ_DATA` outranks the
CLI's own `CPLSetConfigOption("PROJ_LIB", ...)`, so WindNinja loads the old
database instead. The DEM's EPSG:5070 geokeys then fail to resolve and the CLI
dies with `ENGCRS["NAD83 / Conus Albers", "Unknown engineering datum"]` /
`Failed to get lat lon bounds`. `orchestrate.py` strips both PROJ variables
from the WindNinja child; `runfarsite` still gets them.

- **`WINDNINJA_DATA`** may be set to
  `FireBehaviorModels/bin/share/windninja-data` or the CLI's own
  `share\windninja` (preferred). If it is unset and self-discovery fails,
  WindNinja reports `Could not initialize WindNinja, try setting
  WINDNINJA_DATA`.
- **`GDAL_DATA`** may be set to `FireBehaviorModels/bin/share/gdal-data` or the
  CLI's own `share\windninja\gdal-data\data` (preferred).
- **`PROJ_LIB`/`PROJ_DATA`** — leave unset for the WindNinja 4.0 CLI. The repo
  values are for `runfarsite`'s 3.11-era DLL stack only.

On Windows, `FireBehaviorModels/SetEnv.bat` sets PATH plus `GDAL_DATA`/
`PROJ_LIB`/`WINDNINJA_DATA` for `runfarsite` (the embedded 3.11 stack needs the
repo's layout-4 `proj.db`). The standalone CLI needs **only**
`GDAL_DATA`/`WINDNINJA_DATA` — and must not inherit `PROJ_LIB`/`PROJ_DATA` —
and resolves its own DLLs from its install directory, so
`FireBehaviorModels/bin` does **not** need to be on PATH. Avoid adding a
second `gdal.dll`/`proj_9.dll` to PATH when the Python pipeline runs in the same
shell: a foreign GDAL earlier in the search order makes `rasterio` fail with
`DLL load failed … specified procedure could not be found` (the conda-vs-OSGeo
case the Windows recipe documents). Outside Windows the CLI must run under a
runtime that loads the DLLs (e.g. Wine on Linux) or use a native Linux
WindNinja build that bundles the same data files. Set
`WINDNINJA_DATA`/`GDAL_DATA` explicitly when scripting a manual CLI run, and
leave `PROJ_LIB`/`PROJ_DATA` unset; do **not** rely on a shell profile. The
orchestrator computes these for its WindNinja child from the repo layout and
removes the PROJ pair, so the pipeline terminal needs no native data variables
at all.

Input data requirements:

- **DEM/elevation**: `*.asc`, `*.lcp`, `*.tif`, `*.img`, or `*.vrt`; must carry
  a **projection/spatial reference** (WindNinja converts geographic to UTM
  automatically). Alternatively `fetch_elevation` downloads one over HTTPS.
- **Weather model forecasts** (for `wxModelInitialization`): a projected wind/temp/cloud forecast — raw GRIB2/NetCDF via `forecast_filename`, or a WindNinja-readable regridded package such as the 3-km PASTCAST tile above.
- **Network access** only when fetching forecasts, elevation, or station data;
  a fully-local run needs no internet.

---

## 3. Invocation syntax

The CLI accepts options three ways, freely mixed:

```bat
:: 1) a configuration file (text; '#' starts a comment)
WindNinja_cli C:\path\to\cli_wxModelInitialization_diurnal.cfg

:: 2) inline options, space- or '='-separated
WindNinja_cli --num_threads 4 --vegetation=trees --output_wind_height 20

:: 3) both: config file + inline overrides (inline wins on conflict)
WindNinja_cli run.cfg --elevation_file C:/data/fire.asc --vegetation grass

:: response file (same effect as a config file)
WindNinja_cli @options.txt
```

Generic meta-options (`--help`, `--version`, `--citation`,
`--runtime_options`, `--config_file`) and a heuristic: typing
`WindNinja_cli` with no file prints available options). `--runtime_options`
dumps `config_options.csv` from the WindNinja data dir — a table of
*runtime/environment* switches (`WINDNINJA_DATA`, `NINJA_FILL_DEM_NO_DATA`,
`CPL_DEBUG`, GDAL options, solver/env knobs), not the simulation option list;
the simulation options themselves come from the `--help`/bare invocation dump.

Config-file format (official CLI docs):

```
# comment to end of line
num_threads = 12
elevation_file = C:/XXXX/missoula valley.tif
initialization_method = wxModelInitialization
time_zone = America/Denver
wx_model_type = UCAR-NAM-CONUS-12-KM
forecast_duration = 100
output_wind_height = 20.0
units_output_wind_height = ft
vegetation = trees
diurnal_winds = true
mesh_resolution = 250.0
units_mesh_resolution = m
write_goog_output = true
write_shapefile_output = true
write_ascii_output = true
write_farsite_atm = true
write_wx_model_goog_output = true
write_wx_model_shapefile_output = true
write_wx_model_ascii_output = true
```

---

## 4. Initialization methods (required-top-level options)

Every run picks **exactly one** `initialization_method` (values verbatim from
the DLL): `domainAverageInitialization`, `pointInitialization`,
`wxModelInitialization`, `griddedInitialization`.

| Method | Allowed inputs | Typical purpose |
|---|---|---|
| `domainAverageInitialization` | `input_speed`, `input_direction`, `input_wind_height`, `units_input_wind_height` (+ diurnal: `month`/`day`/`hour`/`minute`, `uni_air_temp`, `uni_cloud_cover`) | one uniform wind everywhere, terrain-modulated |
| `pointInitialization` | weather stations: `fetch_station=true`, `fetch_type=bbox`/`stid`, `wx_station_filename`, or point-ini table (station list w/ radius of influence); `number_time_steps`, start/stop `*_year/_month/_day/_hour/_minute` | mesonet observations interpolated across the domain |
| `wxModelInitialization` | `wx_model_type`, `time_zone`, plus the window as **start/stop times** for `PASTCAST-*`, or `forecast_duration` for live NWS forecast types (or `forecast_filename` / `forecast_time`) | drive with NWS model output (live forecast or archived HRRR pastcast) |
| `griddedInitialization` | `input_speed_grid` + `input_dir_grid` (ASCII grids), start/stop times | pre-computed wind rasters, e.g. a coarse run resampled into a fine mesh |

Common required-ish options across methods:

- `elevation_file` **or** `fetch_elevation` (one is mandatory).
- `time_zone` (IANA; e.g. `America/Denver`, or `auto-detect`; values are in
  `windninja-data/date_time_zonespec.csv`). Needed for any time-labelled run.
- `vegetation`: `grass`, `brush`, or `trees`.
- `input_wind_height`/`units_input_wind_height` and
  `output_wind_height`/`units_output_wind_height` (`ft`/`m`).
- `mesh_resolution`/`units_mesh_resolution` **or** `mesh_choice`
  (`coarse`/`medium`/`fine`); leave both unset to use the WindNinja default mesh.
- Simulation window: `start_*`/`stop_*` (year…minute) or
  `number_time_steps` (point runs).

Wind value options: `input_speed`, `input_speed_units`
(`mps`/`mph`/`kph`/`kts`), `output_speed_units` (same value set), and
`input_direction` (degrees, 0–359/360=north). For weather-model runs the speed
and direction are derived from the forecast, not set manually.

`wx_model_type` choices exposed by this DLL (UCAR download names):
`UCAR-GFS-GLOBAL-0.5-DEG`, `UCAR-NDFD-CONUS-2.5-KM`,
`UCAR-RAP-CONUS-13-KM`, `UCAR-NAM-CONUS-12-KM`, `UCAR-NAM-ALASKA-11-KM`
(and companions); the internal forecast-model ids include `gfs_global`,
`hrrr_alaska`, `hrrr_conus`, `hrrr_conus_sub`,
`hires_arw_alaska/conus/guam/hawaii/puerto_rico`,
`nam_alaska/conus/north_america/nest_*`, `rap_conus`, `rap_north_america`,
and HRRR sub-hourly variants. Corresponding fields downloaded are
`TCDC,TMP,UGRD,VGRD` at `2_m_above_ground`, `10_m_above_ground`.

**Mutual exclusivity / requireds**: WindNinja validates mutually exclusive and
missing options and prints a diagnostic instead of running; no run proceeds
until the option set is consistent. When scripting, treat the error stream as
contract, not text to parse for output.

### 4.1 Archived-HRRR (PASTCAST) runs — `wxModelInitialization`

`wx_model_type = PASTCAST-GCP-HRRR-CONUS-3-KM` initializes from the **archived**
HRRR CONUS 3-km pastcast, downloaded over HTTPS from
`storage.googleapis.com/high-resolution-rapid-refresh/…` (no per-run ticket).
WindNinja **4.0 rejects `forecast_duration` for a PASTCAST model** (`Conflicting
options 'wx_model_type' and 'forecast_duration'`) — give the historical window
as whole-hour `start_year…stop_minute` on the `time_zone` clock instead. The
repo's orchestrator **injects the window for you** from `[simulation] start/end`
(converted to the fire-local clock); set the window yourself here only for
standalone CLI runs:

```
start_year  = 2025   start_month = 1   start_day = 6
start_hour  = 16     start_minute = 0
stop_year   = 2025   stop_month  = 1   stop_day  = 6
stop_hour   = 22     stop_minute = 0
```

Every run also pings `ninjastorm.firelab.org` at start-up for a version/message
check. If that host doesn't resolve you'll see
`ERROR 1: Could not resolve host: ninjastorm.firelab.org` — **harmless**: it's a
non-fatal server check (the code logs it and continues) and is unrelated to the
pastcast data download above.

When `write_farsite_atm = true`, the `.atm` writer only accepts two
output-settings combos and **aborts otherwise**: `output_wind_height = 20`
(+ `units_output_wind_height = ft`) with `output_speed_units = mph`, or
`output_wind_height = 10 m` with `output_speed_units = kph`. The repo's runs use
the English combo to match the `.wxs`/FARSITE inputs.

---

## 5. Full option reference (WindNinja 4.0.0 CLI)

> The table below reflects the **WindNinja 4.0.0** CLI option table. Options
> gated behind build flags — `compute_friction_velocity`/
> `friction_velocity_calculation_method`, `compute_emissions`/
> `fire_perimeter_file`, and the NINJAFOAM momentum set
> (`existing_case_directory`/`momentum_flag`/`number_of_iterations`/`mesh_count`/
> `turbulence_output_flag`) — only appear on builds compiled with those
> features. Check a build's exact set with its own `--help` (a bare run dumps
> the option table).

Descriptions are WindNinja's own help text; option names are the config-file /
CLI keys verbatim.

### Generic (meta) options
| Option | Meaning |
|---|---|
| `version` | print version (`4.0.0`, SCM, release date) |
| `config_file` | config file path (a bare filename argument also works) |
| `response_file` | response file; also usable as `@name` |
| `citation` | print the required citation |
| `runtime_options` | print all available configuration options |

### Simulation options — input
| Option | Meaning |
|---|---|
| `num_threads` | threads for the mass/momentum solver |
| `elevation_file` | input elevation: `*.asc, *.lcp, *.tif, *.img`; must be projected |
| `fetch_elevation` | download an elevation file (then used as domain) |
| `north`, `south`, `east`, `west` | bbox of the elevation download |
| `x_center`, `y_center` | center of the download domain |
| `x_buffer`, `y_buffer`, `buffer_units` | distances out from center (`kilometers`, `miles`) |
| `elevation_source` | source for elevation download (e.g. `srtm`) |
| `initialization_method` | one of the four methods in §4 |
| `time_zone` | IANA name or `auto-detect` |
| `wx_model_type` | NWS model (see §4 list); `PASTCAST-GCP-HRRR-CONUS-3-KM` selects the archived HRRR pastcast |
| `forecast_duration` | hours of forecast to download — **live forecast types only**; WindNinja 4.0 rejects it together with a `PASTCAST-*` model |
| `forecast_filename` | already-downloaded forecast file (GRIB2/NC) |
| `forecast_time` | specific UTC run time, format `20200131T180000`; repeatable |
| `match_points` | match simulation to points (true/false) |
| `input_speed`, `input_speed_units` | uniform speed + its units (`mps/mph/kph/kts`) |
| `output_speed_units` | units of written wind fields |
| `input_direction` | uniform wind direction (deg) |
| `input_speed_grid`, `input_dir_grid` | ASCII rasters for `griddedInitialization` |
| `uni_air_temp`, `air_temp_units` | surface air temp and units (`K,C,R,F`) |
| `uni_cloud_cover`, `cloud_cover_units` | cloud cover and units (`fraction/percent/canopy_category`) |
| `start_year…start_minute`, `stop_year…stop_minute` | simulation window; **required (instead of `forecast_duration`) for `PASTCAST-*` models** — whole hours on the `time_zone` clock |
| `number_time_steps` | point-init timestep count |
| `fetch_station` | download station file from Mesonet API (true/false) |
| `fetch_metadata`, `metadata_filename` | station-metadata fetch + output file |
| `fetch_type` | `bbox` (by bounding box) or `stid` (by station ID) |
| `fetch_current_station_data` | latest data (true) vs timeseries (false) |
| `station_buffer`, `station_buffer_units` | fetch radius around DEM |
| `fetch_station_name` | list of station IDs |
| `wx_station_filename` | input weather-station file |
| `input_wind_height`, `units_input_wind_height` | input speed height above vegetation (`ft/m`) |
| `output_wind_height`, `units_output_wind_height` | output height above vegetation (`ft/m`) |
| `vegetation` | `grass`, `brush`, `trees` |
| `diurnal_winds` | include diurnal winds (true/false) |
| `month`, `day`, `hour`, `minute` | simulation time for domain-average diurnal runs |
| `mesh_choice` | `coarse`, `medium`, `fine` |
| `mesh_resolution`, `units_mesh_resolution` | explicit mesh size (`ft/m`) |
| `output_buffer_clipping` | percent clipped off output-file buffers |
| `non_neutral_stability` | use non-neutral stability (true/false) |
| `alpha_stability` | stability exponent; valid range `0 < alpha <= 5` |
| `input_points_file` | file of `lat,long,z` (z m above ground) for point sampling |
| `output_points_file` | file receiving sampled points |

### Output options
| Option | Meaning |
|---|---|
| `write_ascii_output` | write ASCII fire behavior files (true/false) |
| `ascii_out_aaigrid` | AAIGRID format (default true) |
| `ascii_out_json` | JSON ASCII grids (default false) |
| `ascii_out_geog` | write in geographic EPSG:4326 lat/lon (default false) |
| `ascii_out_proj` | write in the DEM's projection coordinates (UTM for WindNinja-downloaded DEMs; default true) |
| `ascii_out_uv` | write u,v vector components (default false) |
| `ascii_out_resolution`, `units_ascii_out_resolution` | grid size for ASCII outputs (`-1` = mesh res) |
| `write_geotiff_output` | write a GeoTIFF (plus `geotiff_out_resolution`/`units_geotiff_out_resolution`) |
| `write_wx_model_geotiff_output` | GeoTIFF of the raw wx-model forecast |
| `write_shapefile_output` | plus `shape_out_resolution`/`units_shape_out_resolution` |
| `write_goog_output` | Google-Earth KMZ (plus `goog_out_resolution`, `goog_out_color_scheme`, `goog_out_vector_scaling`) |
| `write_wx_model_ascii_output` / `_shapefile_output` / `_goog_output` | same outputs for raw wx-model forecast |
| `write_vtk_output` | VTK of the (analytic/mass) mesh |
| `write_pdf_output` | geospatial PDF (`pdf_size`, `pdf_width/height`, `pdf_linewidth`, `pdf_basemap`, `pdf_out_resolution`) |
| `write_farsite_atm` | write a **FARSITE `.atm`** manifest + wind grids; requires `output_wind_height` **20 ft + `output_speed_units` mph**, or **10 m + kph** (any other combo aborts the run) |
| `write_wx_station_kml`, `write_wx_station_csv` | point-init diagnostics |
| `output_path` | directory for outputs |

### Output naming (observed in this repo)
Terrain-resolved per-hour grids are written with a run-labeled basename the
repo tooling relies on:

```
<DEM-basename>_MM-DD-YYYY_HHMM_<res>m_vel.asc      # wind speed, m/s
<DEM-basename>_MM-DD-YYYY_HHMM_<res>m_ang.asc      # wind direction, deg (360=north)
<...>_vel.prj / _ang.prj                            # WKT projection (shapefile-family .prj)
```

Example (from `FireBehaviorModels/atm/`): `palisades_01-01-2025_1600_56m_vel.asc`.
When `write_farsite_atm=true`, the same directory gets an `.atm` whose rows
reference these grids. The companion scripts `tools/hrrr_to_wxs.py --run-root`
and `tools/runroot_to_atm.py` discover these pairs by regex
`MM-DD-YYYY_HHMM`, require both halves per hour, and ignore `PASTCAST-GCP-*`
files (which are WindNinja **inputs**, not outputs).

---

## 6. Embedded use from FARSITE

`runfarsite` embeds this same DLL (checked: `farsite.dll` imports
`WindNinjadll.dll`). When the FARSITE inputs file enables
`GRIDDED_WINDS_GENERATE: Yes`, FARSITE drives a WindNinja forecast/domain run
at `GRIDDED_WINDS_RESOLUTION`, optionally with `GRIDDED_WINDS_DIURNAL: Yes`,
and writes `%OUTPUTBASE%_WindGrids.tif`. Runs are cached: a new gridded-wind
request is reused when wind direction is within `GRIDDED_WINDS_DIRECTION_BIN`
(degs, default tolerance **20°**) and speed within `GRIDDED_WINDS_SPEED_BIN`
(mph, default **5 mph**) of a previous request.

Two in-repo pipelines produce WindNinja grids for **external** FARSITE use (the
`.atm` route, `FARSITE_ATM_FILE`):

1. Configure a WindNinja CLI run with `initialize_method=wxModelInitialization`,
   `wx_model_type=…HRRR…`, `forecast_time`, `elevation_file=<fire DEM or LCP>`,
   and `write_ascii_output=true` → per-hour `_vel.asc`/`_ang.asc` pairs.
2. `python tools/runroot_to_atm.py --run-root <dir> --dem <LCP> …`
   converts m/s → mph, resamples the ~56 m WindNinja mesh onto the 30 m LCP
   grid (FlamMap requires wind grids to match the landscape cell size/extent
   and datum), writes `.prj`, and emits the `.atm` manifest.
3. `python tools/hrrr_to_wxs.py --run-root <same dir> --dem <LCP> …`
   builds the matching hourly weather stream (`.wxs` text pasted into the
   FARSITE `RAWS` section); its wind-coverage gate fails a burn hour that has
   no WindNinja pair.

See `FARSITE-CLI.md` for the `RAWS`/`FARSITE_ATM_FILE` input-switch details.

---

## 7. Common failure modes & gotchas

- **`Could not initialize WindNinja, try setting WINDNINJA_DATA`** — missing/invalid `WINDNINJA_DATA` (or the data files inside it).
- **`ENGCRS["NAD83 / Conus Albers", "Unknown engineering datum"]` / `Failed to get lat lon bounds of the GDAL dataset`** — WindNinja loaded the repo's layout-4 `FireBehaviorModels/bin/share/proj/proj.db` via inherited `PROJ_LIB`/`PROJ_DATA`. Unset both and let the 4.0 CLI find its own `share\windninja\proj-data\data\proj.db`; a manual run must not point PROJ at the repo.
- **"DEM does not contain spatial reference information"** — elevation must be projected; WindNinja cannot operate on a raw elevation raster.
- **"Cannot be identified as a valid weather model initialization file"** — `forecast_filename` is not a readable projected GRIB/NC file.
- **"Cannot initialize with a forecast file in lat/long spacing"** — forecasts must be in a projected CRS.
- **`pointInitialization` + momentum solver** — when the build has the
  NINJAFOAM momentum solver enabled (`momentum_flag=true`), the CLI rejects
  `pointInitialization` (`'pointInitialization' is not a valid
  'initialization_method' if the momentum solver is enabled`); use
  domain-average or wx-model init for momentum runs.
- **`FARSITE atmosphere file (*.atm) cannot be written because the speed units and/or output wind height above ground are incorrect`** — to write a FARSITE `.atm`, `output_speed_units` must be `mph` (or km/h via `output_speed_units=kph` + FARSITE METRIC atm) and `output_wind_height` must be the FARSITE reference height (20 ft).
- **Time mismatches** — `forecast_time` is UTC; `time_zone` maps it to local for diurnal logic. The repo `.wxs`/`.atm` rows are stamped on the fire-local **standard** clock; keep the same clock between WindNinja frames, `.wxs`, and FARSITE burn periods.
- **Speed units ambiguity** — WindNinja native ASCII speed grids are **m/s**; the repo tooling converts them before FARSITE (which expects mph grids for an `ENGLISH .atm`) with `runroot_to_atm.py --units mph`.

---

## 8. LLM-agent quick reference

- To learn a given build's exact options: `WindNinja_cli --runtime_options` (dump) or `WindNinja_cli --help`/`--version`.
- Options are validated; treat a non-zero exit with the printed diagnostic as the contract error, and fix the *option set*, not the output.
- Generate config files programmatically as `name = value` lines, `#`-commentable; never emit `--` inside a config file (only on the command line).
- Wind-Ninja naming for the repo tooling must stay `<base>_MM-DD-YYYY_HHMM_.._vel.asc` / `_ang.asc`, hourly, both present, in one directory.
- All paths used by this repo's helpers are relative to the run CWD; helpers run from the repo root (`python tools/<script>.py`).
- Conda runtime for the Python helpers: `environment.yml` (env name `flammap`; requires numpy/rasterio et al., Python 3.14).
- Cite per `--citation`:
  Forthofer, J.M., Butler, B.W., Wagenbrenner, N.S., 2014. A comparison of three approaches for simulating fine-scale surface winds in support of wildland fire management. Part I. *Int. J. Wildland Fire*, 23:969–931. doi:10.1071/WF12089.
