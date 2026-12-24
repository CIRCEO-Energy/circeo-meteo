"""Live chain: the latest ECMWF AIFS run (open data), as soon as it is complete, for real-time routing.

Finds the most recent 00/06/12/18 UTC run whose last wanted step is published, fetches u10/v10 on the archive box,
regridded like the monthly archive, and writes

    <out>/ecmwf_aifs_live_uv10_0p25_<YYYYMMDDHH>.nc   (dims init=1, lead, lat, lon; same as the archive)
    <out>/latest.json                                 {"init": ..., "file": ..., "product": "aifs", ...}

With --ens, also the latest AIFS-ENS 00/12 UTC run (0.5 deg, --members members): ecmwf_aifsens_live_uv10_0p5_<..>.nc
Publication (workflow live.yml of circeo-meteo-forecasts): release ``ecmwf-aifs-live``, last --keep runs kept.

With --product hres, instead: the latest ECMWF IFS HRES 00/12 UTC run (model ifs, stream oper), u10/v10 every 3 h
to --max-step (72 h by default for this product), same box, grid and layout:
ecmwf_hres_live_uv10_0p25_<YYYYMMDDHH>.nc and latest.json {"hres": {...}} (workflow live-hres.yml, release
``ecmwf-hres-live``). HORIZON adds half its detail between the 6-hourly AIFS steps over the first day of the plan.

    python -m meteo.live --out live [--max-step 240] [--ens --members 50] [--known-init YYYYMMDDHH]
    python -m meteo.live --product hres --out live [--known-init YYYYMMDDHH]

Mirrors (same layout, tried in this order for every run): Google Cloud, AWS, ECMWF. The AWS bucket answers
"503 SlowDown" to whole address ranges (GitHub runners included) for hours, and data.ecmwf.int throttles too: a
throttling answer is "unknown", never "not published", and the next mirror is asked. With --known-init (the run
already published), the chain stops at once when no newer complete run exists: it can run every 30 min for free.
"""
from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

import numpy as np
import pandas as pd
import xarray as xr

from .common import BOX, CFG, regrid, write_nc
from .ecmwf_fetch import LAYOUTS, _url, fetch_run


def _exists(url: str, tries: int = 3) -> bool | None:
    """Probe of the .index sidecar: True (published), False (403/404: not published), None (mirror throttling or
    unreachable after ``tries`` attempts: unknown, ask another mirror)."""
    import requests
    for k in range(tries):
        try:
            r = requests.get(url[:-6] + ".index", timeout=30)
            if r.status_code in (200, 403, 404):
                return r.status_code == 200
            print(f"  probe {r.status_code} {url.rsplit('/', 1)[-1]}", flush=True)
        except Exception as exc:  # noqa: BLE001
            print(f"  probe failed {url.rsplit('/', 1)[-1]}: {exc!r}"[:200], flush=True)
        if k + 1 < tries:
            time.sleep(5 * (k + 1))
    return None


def find_layout(product, day, hh):
    """(layout, None) if the run's first step is on the current mirror, (None, False) if not published there,
    (None, None) if the mirror did not answer."""
    unknown = False
    for lay in LAYOUTS[product]:
        e = _exists(_url(day, hh, lay, 0))
        if e:
            return lay, None
        unknown |= e is None
    return None, (None if unknown else False)

ATTR = "Generated using ECMWF open data (CC-BY-4.0), latest run; real-time chain of CIRCEO HORIZON"


def latest_run(product: str, now: pd.Timestamp, max_step: int, cycles=(0, 6, 12, 18), back: int = 6):
    """(day, hh, mirrors) of the newest run whose step max_step is published, looking back `back` cycles, with the
    mirrors in download order (first: the one that has it complete). For each cycle every mirror is asked: one mirror
    throttling must not make an older run win. A cycle that a mirror reports as not published is final for that
    mirror; the next cycle is only looked at once every mirror has said "not complete" or did not answer."""
    from . import ecmwf_fetch
    t = now.floor("6h")
    for _ in range(back):
        if t.hour in cycles:
            day, hh = t.normalize(), t.hour
            for k, base in enumerate(MIRRORS):
                ecmwf_fetch.BASE = base
                lay, _ = find_layout(product, day, hh)
                if lay is not None and _exists(_url(day, hh, lay, max_step)):
                    return day, hh, list(MIRRORS[k:]) + list(MIRRORS[:k])  # download order: this mirror first
        t -= pd.Timedelta(hours=6)
    return None


MIRRORS = ("https://storage.googleapis.com/ecmwf-open-data",  # no throttling seen (12/2026), clean 404
           "https://ecmwf-forecasts.s3.eu-central-1.amazonaws.com",
           "https://data.ecmwf.int/forecasts")


def build(product: str, out: Path, max_step: int, members: int | None = None, known: str = "") -> Path | None:
    from . import ecmwf_fetch
    cfg = CFG["datasets"]["ecmwf_open"]["products"][product]
    cycles = (0, 12) if product in ("aifs_ens", "oper") else (0, 6, 12, 18)
    found = latest_run(product, pd.Timestamp.now("UTC").tz_localize(None), max_step, cycles)
    if found is None:
        print(f"{product}: no complete run in the last cycles", flush=True)
        return None
    day, hh, mirrors = found
    init = day + pd.Timedelta(hours=hh)
    if known and f"{init:%Y%m%d%H}" <= known:
        print(f"{product}: no new run (newest complete {init:%Y-%m-%d %H}z already published)", flush=True)
        return None
    tag = {"aifs_ens": "aifsens", "oper": "hres"}.get(product, "aifs")
    res = cfg["res"]
    name = f"ecmwf_{tag}_live_uv10_{'0p25' if res == 0.25 else '0p5'}_{init:%Y%m%d%H}.nc"
    f = out / name
    if f.exists():
        return f
    t0 = time.time()
    steps = list(range(0, max_step + 1, 3 if product == "oper" else 6))
    ds, err = None, None
    for base in mirrors:  # a mirror that starts throttling during the download: the next one
        ecmwf_fetch.BASE = base
        print(f"{product} {init:%Y-%m-%d %H}z: source {base}", flush=True)
        try:
            ds = fetch_run(product, day, hh, steps, members if product == "aifs_ens" else None)
            break
        except Exception as exc:  # noqa: BLE001
            err = exc
            print(f"  download failed on {base}: {exc!r}"[:300], flush=True)
    if ds is None:
        raise RuntimeError(f"{product} {init:%Y-%m-%d %H}z: download failed on every mirror") from err
    if len(ds["lead"]) != len(steps):
        raise RuntimeError(f"{product} {init:%Y-%m-%d %H}z: {len(ds['lead'])} of {len(steps)} steps")
    ds = regrid(ds, res).astype("float32").expand_dims(init=[np.datetime64(init, "ns")])
    host = ecmwf_fetch.BASE.split("/")[2]
    write_nc(ds, f, {"source": f"ECMWF open data ({host})", "licence": CFG["datasets"]["ecmwf_open"]["licence"],
                     "attribution": ATTR})
    print(f"{product} {init:%Y-%m-%d %H}z: {dict(ds.sizes)} in {time.time() - t0:.0f}s -> {name}", flush=True)
    return f


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="live")
    ap.add_argument("--product", choices=("aifs", "hres"), default="aifs",
                    help="aifs: AIFS 6-hourly (and AIFS-ENS with --ens); hres: IFS HRES 00/12 UTC, 3-hourly")
    ap.add_argument("--max-step", type=int, default=None, help="last lead (h): default 240 (aifs), 72 (hres)")
    ap.add_argument("--ens", action="store_true")
    ap.add_argument("--members", type=int, default=50)
    ap.add_argument("--lat-min", type=float, default=5.0, help="south edge (HORIZON NA+ zone: trade winds from 5N)")
    ap.add_argument("--known-init", default="", help="YYYYMMDDHH of the run already published: stop if no newer one")
    a = ap.parse_args()
    if a.max_step is None:
        a.max_step = 72 if a.product == "hres" else 240
    BOX["lat_min"] = a.lat_min  # in place: cut_box / target_grid read this dict
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    meta = {"generated_utc": pd.Timestamp.now("UTC").strftime("%Y-%m-%dT%H:%MZ")}
    prods = ("oper",) if a.product == "hres" else ("aifs",) + (("aifs_ens",) if a.ens else ())
    for prod in prods:
        f = build(prod, out, a.max_step, a.members, a.known_init if prod in ("aifs", "oper") else "")
        if f is not None:
            with xr.open_dataset(f) as d:
                meta["hres" if prod == "oper" else prod] = {"file": f.name, "init": str(d["init"].values[0])[:16] + "Z", "source": d.attrs.get("source"),
                              "leads_h": [int(d["lead"].values[0]), int(d["lead"].values[-1])],
                              "box": [float(d["lon"].min()), float(d["lon"].max()),
                                      float(d["lat"].min()), float(d["lat"].max())]}
    (out / "latest.json").write_text(json.dumps(meta, indent=1))
    print(json.dumps(meta), flush=True)


if __name__ == "__main__":
    main()
