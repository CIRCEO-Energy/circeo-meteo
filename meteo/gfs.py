"""NOAA GFS deterministic 10 m wind at native 0.25 deg and hourly output steps (GFS v16 since 2021-03-22).

s3://noaa-gfs-bdp-pds/gfs.<YYYYMMDD>/<HH>/atmos/gfs.t<HH>z.pgrb2.0p25.f<FFF> (+ ``.idx``). Only the
byte ranges of ``UGRD/VGRD:10 m above ground`` are fetched. Purpose: an hourly short-range forecast
to compare with (and blend into) the 3-hourly IFS HRES and the 6-hourly AIFS on the first days.

Output: one file per day (``file: daily``), dims (init, lead, lat, lon), all runs of the day
(``runs``), leads ``leads_h``. A run absent from the source is skipped (the day keeps the others).
"""
from __future__ import annotations

import concurrent.futures as cf
import tempfile
from pathlib import Path

import numpy as np
import pandas as pd
import xarray as xr

from .common import CFG, expand_steps, regrid, res_tag, write_nc
from .gefs import SES, _download, _drop, _open10

BASE = "https://noaa-gfs-bdp-pds.s3.amazonaws.com"
WANTED = (":UGRD:10 m above ground:", ":VGRD:10 m above ground:")
ATTR = "NOAA/NCEP GFS (values cropped/regridded; not original NOAA data, not endorsed by NOAA)"


def _url(day: pd.Timestamp, hh: int, step: int) -> str:
    return f"{BASE}/gfs.{day:%Y%m%d}/{hh:02d}/atmos/gfs.t{hh:02d}z.pgrb2.0p25.f{step:03d}"


def _one(day: pd.Timestamp, hh: int, step: int, tmp: Path) -> xr.Dataset | None:
    url = _url(day, hh, step)
    r = SES.get(url + ".idx", timeout=60)
    if r.status_code != 200:
        return None
    lines = r.text.strip().splitlines()
    offs = [int(ln.split(":")[1]) for ln in lines]
    rng = [(offs[i], offs[i + 1] - 1 if i + 1 < len(offs) else None)
           for i, ln in enumerate(lines) if any(w in ln for w in WANTED)]
    if len(rng) != 2:
        return None
    f = tmp / f"{hh:02d}_{step:03d}.grib2"
    for attempt in range(3):  # truncated transfers happen: re-fetch
        try:
            _download(url, f, rng)
            ds = _drop(_open10(f)[["u10", "v10"]])
            break
        except Exception as exc:  # noqa: BLE001 (PrematureEndOfFile, EOFError, KeyError, ...)
            print(f"  gfs {day:%Y-%m-%d} {hh:02d}z f{step:03d}: {exc!r:.100}"
                  f"{', re-fetch' if attempt < 2 else ', skipped'}", flush=True)
            ds = None
    f.unlink(missing_ok=True)
    return None if ds is None else ds.expand_dims(lead=[np.int16(step)])


def run(day: pd.Timestamp, hh: int, tmp: Path, steps: list[int], res: float) -> xr.Dataset | None:
    """One run (init = day + hh), all wanted leads; None if the run is absent or incomplete."""
    with cf.ThreadPoolExecutor(16) as ex:
        got = [g for g in ex.map(_one, [day] * len(steps), [hh] * len(steps), steps,
                                 [tmp] * len(steps)) if g is not None]
    if len(got) < len(steps):
        # an incomplete run (not yet fully published, or holes) is not kept: the daily
        # workflow re-checks the last days and fetches it later
        print(f"gfs {day:%Y-%m-%d} {hh:02d}z: {len(got)}/{len(steps)} leads, not kept", flush=True)
        return None
    ds = regrid(xr.concat(got, "lead").sortby("lead"), res).astype("float32")
    return ds.expand_dims(init=[np.datetime64(day + pd.Timedelta(hours=hh), "ns")])


def build_month(year: int, month: int, out: Path, days: list[int] | None = None,
                runs: list[int] | None = None) -> list[Path]:
    D = CFG["datasets"]["gfs_det"]
    steps = expand_steps(D["leads_h"])
    runs = runs if runs is not None else D["runs"]
    first = pd.Timestamp(year, month, 1)
    dates = [d for d in pd.date_range(first, first + pd.offsets.MonthEnd(0), freq="D")
             if not days or d.day in days]
    stem = f"gfs_det_uv10_{res_tag(D['res'])}"
    attrs = {"source": D["source"], "licence": D["licence"], "attribution": ATTR}
    files = []
    for d in dates:
        parts = []
        for hh in runs:
            with tempfile.TemporaryDirectory() as td:
                ds = run(d, hh, Path(td), steps, D["res"])
            if ds is not None:
                parts.append(ds)
                print(f"gfs {d:%Y-%m-%d} {hh:02d}z ok ({ds.sizes['lead']} leads)", flush=True)
        if not parts:
            print(f"gfs {d:%Y-%m-%d} MISSING", flush=True)
            continue
        files.append(write_nc(xr.concat(parts, "init"), out / f"{stem}_{d:%Y%m%d}.nc", attrs))
    return files
