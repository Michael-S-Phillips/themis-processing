"""THEMIS IR production pipeline, v2 (calibrated RDR input).

    RDR (.QUB, team-calibrated radiance, W cm-2 sr-1 um-1)
      -> thm2isis -> UNITS GATE (band-9 BT vs PDS index temperatures)
      -> spiceinit -> cam2map -> [maptrim crop]
      -> <id>.cub (radiance, no rescaling)
      -> Rogers/Bandfield TES-based atmospheric correction (themis_atm_correct.dv): TES footprint
         query + per-footprint transmittances (themis_correct)
      -> [default --atm-mode regional] E for every pixel (themis_emissivity_full.dv), then
         surf = E / T(row), T = median footprint transmittance within a 1 deg latitude window
         (regional_atm.py; per-footprint result kept as surf_footprint)
      -> QA (coverage, emissivity ranges) -> georef sidecar -> cleanup
    Every step is checked; nothing falls back silently. Each scene gets a
    <id>.manifest.json recording inputs, parameters, versions, timings and QA.

Why v2: v1 (themis_pipeline_legacy_edr.py) fed raw 8-bit EDR data numbers x 1e-5
to the atmospheric correction as if they were radiance (validation audit
2026-11-16, massif-themis-analysis/wiki/methods/themis-pipeline-validation.md).

Optional --ingest runbook replaces thm2isis/copy with A. D. Rogers'
thm_pre_process.dv / thm_post_process.dv (davinci library), i.e. the expert
recipe in atm_steps/themis_proc_with_full_atm_corr.txt. Which mode becomes
production is decided by the validation comparison.

Usage (conda env `isis`):
    python themis_pipeline.py /path/I17888007RDR.QUB --workdir work/I17888007 \
        --index-csv catalog/rdr_scene_index.csv --atm-minlat -52.4 --atm-maxlat -35.1
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

PIPELINE_VERSION = "2.2.0"          # 2.1: regional-atmosphere correction (regional_atm.py) by default
# 2.2.0 (2026-12-11): thm_post_process.dv runs on the full projected strip and is cropped by pixel offset
# afterwards. On the cropped lev2, thm.rectify failed and deplaid, arc() and destreak were skipped silently,
# so <id>.cub was the lev2 unchanged (design: docs/superpowers/specs/2026-12-10-post-process-before-crop-design.md).
ATM_HEIGHT_KM = 1 / 0.03                # regional_atm height term (P2h, 2026-12-02); 0 = row-only, as before
# 2026-11-24: partial-band and TES-outage fixes kept at 2.1.1. Nothing changes for 10-band scenes, so ok
# scenes are not reprocessed; runs with the fixes show the steps band_check and pad_bands in their manifests.
# 2026-11-25: an empty TES result is checked against the ASU database (tes_db_error); a database fault fails
# as tes_query_failed instead of no_tes_footprints / atm_empty.
log = logging.getLogger("themis")

ATM_STEPS_DIR = Path(os.environ.get("THEMIS_ATM_STEPS", Path(__file__).resolve().parents[1] / "atm_steps"))
DAVINCI_ENV_FILE = Path(os.environ.get("THEMIS_DAVINCI_ENV", Path.home() / "local" / "davinci" / "etc" / "davinci.env"))
# The runbook scripts (thm_pre/post_process.dv) need davinci's isis3 I/O module. On the Mac mini
# that module links ISIS 9 (x86_64 only), so it lives in a separate x86_64 davinci build
# (build_davinci_isis3_macos.sh); every other davinci call keeps using DAVINCI_ENV_FILE.
RUNBOOK_DAVINCI_ENV_FILE = Path(os.environ.get(
    "THEMIS_DAVINCI_RUNBOOK_ENV", Path.home() / "local" / "davinci-x86" / "etc" / "davinci.env"))
SPICE_WEB = os.environ.get("THEMIS_SPICEINIT_WEB", "0") == "1"   # use the USGS SPICE web service instead of local ISISDATA kernels
C1, C2 = 1.191042e8, 1.4387752e4          # Planck constants: W m-2 sr-1 um-1 um^4 ; um K


class PipelineError(RuntimeError):
    """A step failed; .status is the manifest status code."""
    def __init__(self, status: str, msg: str):
        super().__init__(msg)
        self.status = status


# ----------------------------------------------------------------------------- paths / manifest
@dataclass
class Paths:
    src: Path
    workdir: Path
    stem: str                       # 9-char THEMIS id, e.g. I17888007

    @classmethod
    def build(cls, src: Path, workdir: Path) -> "Paths":
        m = re.match(r"^(I\d{8})", src.name, flags=re.I)
        if not m:
            raise PipelineError("bad_input", f"cannot parse THEMIS IR id from {src.name}")
        return cls(src=src, workdir=workdir, stem=m.group(1).upper())

    def f(self, suffix: str) -> Path:
        return self.workdir / f"{self.stem}{suffix}"

    @property
    def lev1(self): return self.f(".lev1.cub")
    @property
    def lev2(self): return self.f(".lev2.cub")
    @property
    def lev2full(self): return self.f(".lev2full.cub")     # uncropped lev2, input of thm_post_process.dv
    @property
    def ppfull(self): return self.f(".ppfull.cub")         # thm_post_process.dv output before the crop
    @property
    def canonical(self): return self.f(".cub")             # what themis_correct reads
    @property
    def tes_hdf(self): return self.f("_tes.hdf")
    @property
    def emiss_hdf(self): return self.f("_emiss.hdf")
    @property
    def tesover(self): return self.workdir / f"tesover_{self.stem}.hdf"
    @property
    def georef(self): return self.f(".georef.json")
    @property
    def manifest(self): return self.f(".manifest.json")


@dataclass
class Manifest:
    path: Path
    data: dict = field(default_factory=dict)

    @classmethod
    def load_or_new(cls, path: Path) -> "Manifest":
        if path.exists():
            try:
                return cls(path, json.loads(path.read_text()))
            except Exception:
                pass
        return cls(path, {"steps": {}})

    def step(self, name: str, **kv):
        self.data.setdefault("steps", {}).setdefault(name, {}).update(kv)
        self.save()

    def save(self):
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self.data, indent=2, default=str))
        tmp.replace(self.path)


# ----------------------------------------------------------------------------- helpers
def run(cmd: list[str], env: dict, *, cwd: Path | None = None, check: bool = True) -> str:
    """Run a command, log its output, raise on non-zero exit (unless check=False)."""
    log.info("$ %s", " ".join(map(str, cmd)))
    r = subprocess.run(cmd, capture_output=True, text=True, env=env, cwd=cwd, errors="replace")
    out = (r.stdout or "") + (r.stderr or "")
    for line in out.splitlines():
        log.info("  %s", line)
    if check and r.returncode != 0:
        raise PipelineError("command_failed", f"exit {r.returncode}: {' '.join(map(str, cmd))}")
    return out + f"\n__returncode__={r.returncode}"


def atomic_isis(cmd_builder, final: Path, env: dict, **kw) -> str:
    """Run an ISIS command that writes `to=`, via a temp name, then rename."""
    tmp = final.with_name(final.stem + ".partial.cub")
    if tmp.exists():
        tmp.unlink()
    out = run(cmd_builder(tmp), env, **kw)
    if not tmp.exists() or tmp.stat().st_size == 0:
        raise PipelineError("command_failed", f"{final.name}: command produced no output")
    tmp.replace(final)
    return out


def md5(path: Path, chunk: int = 1 << 20) -> str:
    h = hashlib.md5()
    with open(path, "rb") as fh:
        for b in iter(lambda: fh.read(chunk), b""):
            h.update(b)
    return h.hexdigest()


def product_type(src: Path) -> str:
    """'RDR' or 'EDR' from the PDS label, not just the file name."""
    with open(src, "rb") as fh:
        head = fh.read(32768).decode("latin1", errors="replace")
    m = re.search(r"DATA_SET_ID\s*=\s*\"?([A-Z0-9\-]+)", head)
    ds = m.group(1) if m else ""
    if "IRRDR" in ds:
        return "RDR"
    if "IREDR" in ds:
        return "EDR"
    raise PipelineError("bad_input", f"{src.name}: not a THEMIS IR EDR/RDR (DATA_SET_ID={ds!r})")


WAC_FILTERS = (3, 4, 5, 7, 8, 9)               # THEMIS bands WAC/CSFM need (paper band set)


def _isis_label(path: Path) -> str:
    with open(path, "rb") as fh:
        return fh.read(1 << 20).split(b"\x00")[0].decode("latin1", errors="replace")


def cube_filters(path: Path) -> list[int]:
    """THEMIS filter (band) numbers of a cube's bands, in file order, from BandBin FilterNumber.

    Most IR observations carry all ten filters, but some were acquired with a subset (e.g. 3-10 or
    4, 9, 10). Positions then differ from THEMIS band numbers, so bands are looked up by filter."""
    m = re.search(r"FilterNumber\s*=\s*\(([^)]*)\)", _isis_label(path), re.S)
    if not m:
        raise PipelineError("bad_input", f"{path.name}: no BandBin FilterNumber in the label")
    return [int(float(x)) for x in m.group(1).replace("\n", " ").split(",") if x.strip()]


def check_filters(path: Path) -> list[int]:
    """Partial-band observations are fine only if every WAC/CSFM band is present."""
    f = cube_filters(path)
    missing = [b for b in WAC_FILTERS if b not in f]
    if missing:
        raise PipelineError("partial_bands", f"filters {f}: missing WAC/CSFM bands {missing}")
    return f


# THEMIS IR BandBin for the full ten-filter layout (from the labels of ten-band cubes)
THEMIS_BANDBIN = {"OriginalBand": list(range(1, 11)), "FilterNumber": list(range(1, 11)),
                  "BandNumber": list(range(1, 11)),
                  "Center": [6.78, 6.78, 7.93, 8.56, 9.35, 10.21, 11.04, 11.79, 12.57, 14.88],
                  "Width": [1.01, 1.01, 1.09, 1.16, 1.2, 1.1, 1.19, 1.07, 0.81, 0.87]}
ISIS_NULL_F4 = np.frombuffer(bytes.fromhex("fbff7fff"), "<f4")[0]     # ISIS3 Real NULL (0xFF7FFFFB)
FILTER_WL = dict(zip(THEMIS_BANDBIN["FilterNumber"], THEMIS_BANDBIN["Center"]))   # filter -> um


def pad_to_ten_bands(cube: Path) -> dict:
    """Rewrite a partial-band cube in the full ten-filter layout, missing filters as ISIS NULL.

    themis_correct, themis_emissivity_full.dv and everything downstream index THEMIS bands by
    position ([,,1:9], band 9 = 12.57 um). A cube acquired with filters 3-10 would put 14.88 um in
    position 9. Only BandSequential Real cubes (what thm_post_process.dv writes) are handled; the
    label keeps its size, objects after the core (History) are moved and their StartByte updated."""
    f = cube_filters(cube)
    if f == list(range(1, 11)):
        return {"filters": f, "padded": False}
    raw = cube.read_bytes()
    lab_end = raw.index(b"\x00") if b"\x00" in raw[:1 << 20] else None
    txt = raw[:lab_end].decode("latin1")
    core = txt[txt.find("Object = Core"):]
    g = lambda k: re.search(r"^\s*" + k + r"\s*=\s*(\S+)", core, re.M).group(1)
    if g("Format") != "BandSequential" or g("Type") != "Real" or g("ByteOrder") != "Lsb":
        raise PipelineError("partial_bands", f"cannot pad {cube.name}: {g('Format')} {g('Type')} {g('ByteOrder')}")
    S, L, B, start = int(g("Samples")), int(g("Lines")), int(g("Bands")), int(g("StartByte")) - 1
    if B != len(f):
        raise PipelineError("partial_bands", f"{cube.name}: Bands={B} but {len(f)} filter numbers")
    nb = S * L * 4
    core_end = start + B * nb
    new_core = bytearray(np.full(S * L * 10, ISIS_NULL_F4, "<f4").tobytes())
    for i, flt in enumerate(f):
        new_core[(flt - 1) * nb:flt * nb] = raw[start + i * nb:start + (i + 1) * nb]
    shift = (10 - B) * nb
    # label edits: band count, BandBin arrays, StartByte of every object stored after the core
    new = re.sub(r"(Object = Core.*?Bands\s*=\s*)\d+", lambda m: m.group(1) + "10", txt, count=1, flags=re.S)
    for k, v in THEMIS_BANDBIN.items():
        new = re.sub(r"(\n\s*" + k + r"\s*=\s*)\([^)]*\)", lambda m: m.group(1) + "(" + ", ".join(map(str, v)) + ")",
                     new, count=1)
    def move(m):
        sb = int(m.group(2))
        return m.group(1) + str(sb + shift if sb - 1 >= core_end else sb)
    new = re.sub(r"(\n\s*StartByte\s*=\s*)(\d+)", move, new)
    lab = new.encode("latin1")
    if len(lab) > start:
        raise PipelineError("partial_bands", f"{cube.name}: padded label ({len(lab)} B) exceeds {start} B")
    out = lab + b"\x00" * (start - len(lab)) + bytes(new_core) + raw[core_end:]
    tmp = cube.with_suffix(".pad.partial")
    tmp.write_bytes(out)
    tmp.replace(cube)
    return {"filters": f, "padded": True, "null_filters": [b for b in range(1, 11) if b not in f]}


def read_isis_band(path: Path, band: int, *, by_filter: bool = False) -> np.ndarray:
    """Read one band of an ISIS3 cube (Tile or BandSequential); specials -> NaN.

    band is the 1-based position in the file, or the THEMIS filter number with by_filter=True."""
    if by_filter:
        f = cube_filters(path)
        if band not in f:
            raise PipelineError("partial_bands", f"{path.name}: no filter {band} (filters {f})")
        band = f.index(band) + 1
    txt = _isis_label(path)
    core = txt[txt.find("Object = Core"):]
    g = lambda k: re.search(r"^\s*" + k + r"\s*=\s*(\S+)", core, re.M).group(1)
    S, L = int(g("Samples")), int(g("Lines"))
    start = int(g("StartByte")) - 1
    typ = {"Real": "f4", "SignedWord": "i2", "UnsignedByte": "u1", "UnsignedWord": "u2"}[g("Type")]
    dt_ = np.dtype(("<" if g("ByteOrder") == "Lsb" else ">") + typ)
    base, mult = float(g("Base")), float(g("Multiplier"))
    out = np.empty((L, S), np.float32)
    with open(path, "rb") as fh:
        if g("Format") == "Tile":
            ts, tl = int(g("TileSamples")), int(g("TileLines"))
            nts, ntl = -(-S // ts), -(-L // tl)
            tb = ts * tl * dt_.itemsize
            for r in range(ntl):
                for c in range(nts):
                    fh.seek(start + (((band - 1) * ntl + r) * nts + c) * tb)
                    t = np.frombuffer(fh.read(tb), dtype=dt_).reshape(tl, ts)
                    out[r*tl:min((r+1)*tl, L), c*ts:min((c+1)*ts, S)] = t[:min(tl, L-r*tl), :min(ts, S-c*ts)]
        else:
            nb = S * L * dt_.itemsize
            fh.seek(start + (band - 1) * nb)
            out[:] = np.frombuffer(fh.read(nb), dtype=dt_).reshape(L, S)
    if typ == "f4":
        out[(out < -1e30) | (out > 1e30)] = np.nan
    else:
        out = out * mult + base
    return out


def brightness_temp(L_w_m2_um: np.ndarray, lam_um: float) -> np.ndarray:
    return C2 / (lam_um * np.log1p(C1 / (lam_um ** 5 * L_w_m2_um)))


def planck(lam_um: float, T: np.ndarray) -> np.ndarray:
    """Blackbody radiance, W m-2 sr-1 um-1."""
    return C1 / lam_um ** 5 / np.expm1(C2 / (lam_um * T))


# ----------------------------------------------------------------------------- map grids (2.2.0)
def map_corner(path: Path) -> tuple[float, float, float, int, int]:
    """(UpperLeftCornerX m, UpperLeftCornerY m, PixelResolution m/px, samples, lines) from an ISIS label."""
    import pvl
    lab = pvl.loads(_isis_label(path))["IsisCube"]
    q = lambda v: float(getattr(v, "value", v))
    m, d = lab["Mapping"], lab["Core"]["Dimensions"]
    return (q(m["UpperLeftCornerX"]), q(m["UpperLeftCornerY"]), q(m["PixelResolution"]),
            int(d["Samples"]), int(d["Lines"]))


def pixel_offset(full: Path, sub: Path, tol: float = 0.1) -> tuple[int, int]:
    """0-based (sample, line) of sub's upper-left pixel in full's grid. Raises grid_mismatch unless both
    offsets are within tol of whole pixels, the resolutions agree and sub lies inside full."""
    fx, fy, fr, fns, fnl = map_corner(full)
    sx, sy, sr, sns, snl = map_corner(sub)
    if abs(fr - sr) > 1e-5 * fr:          # davinci-written labels keep ~6 significant figures (104.365)
        raise PipelineError("grid_mismatch", f"{sub.name} resolution {sr} vs {full.name} {fr}")
    s, l = (sx - fx) / fr, (fy - sy) / fr
    si, li = round(s), round(l)
    if abs(s - si) > tol or abs(l - li) > tol:
        raise PipelineError("grid_mismatch", f"{sub.name} offset in {full.name} is ({s:.3f}, {l:.3f}) px, not whole pixels")
    if si < 0 or li < 0 or si + sns > fns or li + snl > fnl:
        raise PipelineError("grid_mismatch", f"{sub.name} ({sns}x{snl} at {si},{li}) outside {full.name} ({fns}x{fnl})")
    return si, li


def crop_by_offset(src: Path, dst: Path, sample: int, line: int, ns: int, nl: int, env: dict) -> None:
    """ISIS crop at a 0-based pixel offset, written BandSequential (as pad_to_ten_bands needs)."""
    if dst.exists():
        dst.unlink()
    run(["crop", f"from={src}", f"to={dst}+BandSequential", f"sample={sample + 1}", f"line={line + 1}",
         f"nsamples={ns}", f"nlines={nl}"], env)
    if not dst.exists():
        raise PipelineError("command_failed", f"crop of {src.name} produced no output")


# ----------------------------------------------------------------------------- post-process gates (2.2.0)
POST_PROCESS_FAILURES = ("Cannot rectify", "Cannot find the corners", "not a struct")


def post_process_errors(log_text: str) -> list[str]:
    """Failure messages of thm_post_process.dv found in its output (rectify failed, later steps skipped)."""
    return [s for s in POST_PROCESS_FAILURES if s in log_text]


def _valid_pair(lev2: Path, canon: Path):
    fl, fc = cube_filters(lev2), cube_filters(canon)
    for f in range(3, 10):
        if f in fl and f in fc:
            a = read_isis_band(lev2, f, by_filter=True).astype(np.float64)
            b = read_isis_band(canon, f, by_filter=True).astype(np.float64)
            if a.shape != b.shape:
                raise PipelineError("grid_mismatch", f"filter {f}: {canon.name} {b.shape} vs {lev2.name} {a.shape}")
            yield f, a, b, np.isfinite(a) & np.isfinite(b) & (a > 0) & (b > 0)


def check_post_process_changed(lev2: Path, canon: Path) -> None:
    """post_process_failed if the post-processed cube equals the lev2 in every band 3-9 (nothing ran)."""
    if all(np.array_equal(a[ok], b[ok]) for _, a, b, ok in _valid_pair(lev2, canon)):
        raise PipelineError("post_process_failed", f"{canon.name} equals {lev2.name} in bands 3-9")


def removed_fraction(lev2: Path, canon: Path) -> dict[int, float]:
    """Per filter 3-9: median(lev2 - canonical) / median(lev2) over pixels valid in both."""
    out = {}
    for f, a, b, ok in _valid_pair(lev2, canon):
        if ok.any():
            out[f] = round(float(np.median(a[ok] - b[ok]) / np.median(a[ok])), 4)
    return out


def additive_intercept(cube: Path, block: int = 200, min_sd_K: float = 3.0) -> dict:
    """QA: additive radiance left in a radiance cube. In row blocks of `block` lines whose Tmax (maximum
    brightness temperature over filters 3-9) has SD >= min_sd_K, fit L = a B(Tmax) + c per filter; ratio =
    median over blocks of c / median B. Post-processing (arc) should bring it below 0.01 in bands 4-8."""
    fl = [f for f in cube_filters(cube) if 3 <= f <= 9]
    L = {f: read_isis_band(cube, f, by_filter=True).astype(np.float64) * 1e4 for f in fl}   # W cm-2 -> W m-2
    L = {f: v for f, v in L.items() if np.any(np.isfinite(v) & (v > 0))}   # padded (all-NULL) filters dropped
    fl = list(L)
    valid = np.all([np.isfinite(v) & (v > 0) for v in L.values()], axis=0)
    import warnings
    with np.errstate(all="ignore"), warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)          # all-NaN pixels outside the strip
        Tmax = np.nanmax([np.where(valid, brightness_temp(L[f], FILTER_WL[f]), np.nan) for f in fl], axis=0)
    per = {f: [] for f in fl}
    n = 0
    for r0 in range(0, valid.shape[0], block):
        v = valid[r0:r0 + block]
        t = Tmax[r0:r0 + block][v]
        if t.size < 100 or np.std(t) < min_sd_K:
            continue
        n += 1
        for f in fl:
            x = planck(FILTER_WL[f], t)
            a, c = np.linalg.lstsq(np.c_[x, np.ones_like(x)], L[f][r0:r0 + block][v], rcond=None)[0]
            per[f].append(c / np.median(x))
    return dict(n_blocks=n, ratio={f: round(float(np.median(r)), 4) for f, r in per.items() if r})


def ensure_env() -> dict:
    for b in ("thm2isis", "spiceinit", "cam2map", "maptrim"):
        if shutil.which(b) is None:
            raise PipelineError("env", f"{b} not on PATH; `conda activate isis` first")
    env = os.environ.copy()
    if not env.get("ISISDATA"):
        cand = Path.home() / "isis_data"
        if cand.exists():
            env["ISISDATA"] = str(cand)
    if DAVINCI_ENV_FILE.exists():
        out = subprocess.run(["bash", "-c", f"source {DAVINCI_ENV_FILE} && env"],
                             capture_output=True, text=True, env=env).stdout
        for line in out.splitlines():
            if "=" in line:
                k, _, v = line.partition("="); env[k] = v
    # Batch runs must not pop up windows: themis_tes_overlay.dav calls display(), which writes an
    # extension-less PNG to $TMPDIR/dv_<pid>/ and runs $DV_VIEWER on it (`open` on macOS -> TextEdit).
    # THEMIS_DV_VIEWER=open restores previews for interactive debugging.
    env["DV_VIEWER"] = os.environ.get("THEMIS_DV_VIEWER", "true")
    # The active (isis) env's GDAL/OGR tools must win over any system copies (e.g. MacPorts
    # /opt/local/bin on the Mac mini, whose GDAL cannot find a PROJ database): davinci's
    # read_geo and shape2georaster shell out to gdalinfo, gdal_translate and ogr2ogr.
    if env.get("CONDA_PREFIX"):
        cbin = str(Path(env["CONDA_PREFIX"]) / "bin")
        parts = [d for d in env.get("PATH", "").split(os.pathsep) if d and d != cbin]
        env["PATH"] = os.pathsep.join([cbin] + parts)
        env.setdefault("DV_GDAL_PATH", cbin)
    if not any((Path(d) / "davinci").is_file() for d in env.get("PATH", "").split(os.pathsep)):
        raise PipelineError("env", "davinci not found (source ~/local/davinci/etc/davinci.env)")
    if "PROJ_DATA" not in env and "PROJ_LIB" not in env:
        log.warning("PROJ_DATA not set: shape2georaster/ogr2ogr may fail (run from an activated isis env)")
    return env


def runbook_env(env: dict) -> dict:
    """env for thm_pre/post_process.dv: the davinci build that has the isis3 I/O module."""
    if not RUNBOOK_DAVINCI_ENV_FILE.exists() or RUNBOOK_DAVINCI_ENV_FILE == DAVINCI_ENV_FILE:
        return env
    out = subprocess.run(["bash", "-c", f"source {RUNBOOK_DAVINCI_ENV_FILE} && env"],
                         capture_output=True, text=True, env=env).stdout
    renv = dict(env)
    for line in out.splitlines():
        if "=" in line:
            k, _, v = line.partition("="); renv[k] = v
    # Something in the x86_64 runbook path is coverage-instrumented and drops a 2.6 MB
    # default.profraw into the workdir; discard it.
    renv.setdefault("LLVM_PROFILE_FILE", "/dev/null")
    return renv


ASU_LIBRARY_SOURCE = 'source("/themis/lib/dav_lib/library/library_mars.dvrc")'


UDDW_CALL = "work=uddw(opt.from,"
RECTIFY_CALL = "data.cube=thm.rectify(data.cube,null=-32768)"


def runbook_script(renv: dict, name: str, workdir: Path, stage_rdr: Path | None = None,
                   rectified: Path | None = None) -> Path:
    """Local copy of a runbook script that loads the portable davinci library.

    thm_pre/post_process.dv start with source() of ASU's internal library_mars.dvrc
    (/themis/lib/dav_lib, ASU GDAL, ASU DB settings). library_linux.dvrc loads the same
    science libraries (themis_science, themis_isis3, thm module) but honours DV_HOME/DV_LIB/
    DV_GDAL_PATH from the environment.

    stage_rdr (thm_pre_process.dv only): a local copy of the scene's RDR. uddw(http=1) downloads the
    RDR to $TMPDIR/<id>RDR.QUB only if that file does not exist, and davinci's $TMPDIR is a new
    dv_<pid> folder per process, so one line copying the local RDR there is inserted before the uddw
    call. The scene id still goes to uddw, so its database lookups are unchanged.

    rectified (thm_post_process.dv only): an HDF5 file written by camera_rectify.write_struct, loaded in place of
    thm.rectify()'s result. Nothing else in the script is changed.
    """
    src = Path(renv.get("DV_LIB", "")) / "bin" / name
    if not src.exists():
        raise PipelineError("env", f"missing {src}")
    txt = src.read_text(errors="replace")
    if ASU_LIBRARY_SOURCE not in txt:
        raise PipelineError("env", f"{src}: expected ASU library source() line not found; check the script")
    txt = txt.replace(ASU_LIBRARY_SOURCE, 'source($DV_LIB+"/library_linux.dvrc")', 1)
    if stage_rdr is not None:
        if UDDW_CALL not in txt:
            raise PipelineError("env", f"{src}: expected uddw call not found; cannot stage the local RDR")
        if "'" in str(stage_rdr):
            raise PipelineError("env", f"cannot stage an RDR path containing a quote: {stage_rdr}")
        stage = f"system(\"cp '{stage_rdr}' '\"+$TMPDIR+\"/\"+opt.from+\"RDR.QUB'\")\n"
        txt = txt.replace(UDDW_CALL, stage + UDDW_CALL, 1)
    if rectified is not None:
        if txt.count(RECTIFY_CALL) != 1:
            raise PipelineError("env", f"{src}: expected thm.rectify call not found; cannot load {rectified.name}")
        txt = txt.replace(RECTIFY_CALL, f'data.cube=load("{rectified}")')
    out = workdir / f"_{name}"
    out.write_text(txt)
    return out


# ----------------------------------------------------------------------------- steps
def local_rdr(stem: str, rdr_dir: Path | None) -> Path | None:
    """<rdr_dir>/<id>RDR.QUB if it exists and is non-empty (download_rdrs.py writes this layout)."""
    if rdr_dir is None:
        return None
    f = Path(rdr_dir) / f"{stem}RDR.QUB"
    return f if f.exists() and f.stat().st_size > 0 else None


def step_ingest(p: Paths, env: dict, mode: str, rdr_dir: Path | None = None):
    if p.lev1.exists() and p.lev1.stat().st_size == 0:
        p.lev1.unlink()                     # left by a failed runbook fetch; refetch
    if p.lev1.exists():
        return "exists"
    if mode == "rdr":
        atomic_isis(lambda t: ["thm2isis", f"from={p.src}", f"to={t}"], p.lev1, env)
    else:  # runbook: Rogers' thm_pre_process.dv takes the id and builds lev1 itself
        renv = runbook_env(env)
        staged = local_rdr(p.stem, rdr_dir)
        run(["davinci", "-q", "-f", str(runbook_script(renv, "thm_pre_process.dv", p.workdir, stage_rdr=staged)),
             f"from={p.stem}", f"to={p.lev1}"], renv, cwd=p.workdir)
        if not p.lev1.exists():
            raise PipelineError("command_failed", "thm_pre_process.dv produced no lev1")
        if p.lev1.stat().st_size == 0:
            # uddw(http=1) downloads the RDR from ASU; when ASU's query/download service is down it
            # leaves an empty or non-PDS file and thm_pre_process writes a 0-byte lev1 (2026-11-20 outage)
            p.lev1.unlink()
            how = f"staged local RDR {staged}" if staged else "ASU download"
            raise PipelineError("fetch_failed", f"thm_pre_process.dv wrote an empty lev1 ({how} failed?)")
        return f"done (local RDR {staged.name})" if staged else "done (ASU download)"
    return "done"


def units_gate(cube: Path, t_lo: float | None, t_hi: float | None, tol: float) -> dict:
    """Band-9 BT from the cube median must agree with the PDS index temperatures.

    Catches uncalibrated input (raw EDR DN gives ~350 K) and unit/scale errors.
    """
    b9 = read_isis_band(cube, 9, by_filter=True)
    v = b9[np.isfinite(b9) & (b9 > 0)]
    if v.size < 1000:
        raise PipelineError("failed_units_gate", f"band 9 has only {v.size} valid pixels")
    frac_int = float(np.mean(v[:100000] == np.round(v[:100000])))
    T = float(np.median(brightness_temp(v * 1e4, 12.57)))      # W cm-2 -> W m-2
    if t_lo is not None and t_hi is not None and np.isfinite(t_lo) and np.isfinite(t_hi):
        lo, hi, basis = t_lo - tol, t_hi + tol, "pds_index"
    else:
        lo, hi, basis = 170.0, 320.0, "absolute_daytime_range"
    res = dict(bt_b9_median_K=round(T, 2), accept_lo_K=lo, accept_hi_K=hi, basis=basis,
               integer_fraction=round(frac_int, 3), median_radiance=float(np.median(v)))
    if frac_int > 0.99:
        raise PipelineError("failed_units_gate", f"values are integer-valued (raw DN?): {res}")
    if not (lo <= T <= hi):
        raise PipelineError("failed_units_gate", f"band-9 BT {T:.1f} K outside [{lo:.1f}, {hi:.1f}]: {res}")
    return res


def step_spiceinit(p: Paths, env: dict):
    run(["spiceinit", f"from={p.lev1}"] + (["web=true"] if SPICE_WEB else []), env)


def step_cam2map(p: Paths, env: dict, map_template: Path | None):
    if p.lev2.exists():
        return "exists"
    extra = [f"map={map_template}", "matchmap=true"] if map_template else []
    atomic_isis(lambda t: ["cam2map", f"from={p.lev1}", f"to={t}", *extra], p.lev2, env)
    return "done"


def step_crop(p: Paths, env: dict, bbox: tuple[float, float, float, float] | None):
    """maptrim CROP to the target-polygon bbox (clamped to the cube). Returns the bbox applied."""
    if bbox is None:
        return None
    import pvl
    mg = pvl.load(str(p.lev2))["IsisCube"]["Mapping"]
    marker = p.f(".lev2.cropped")
    if "MinimumLatitude" not in mg and marker.exists():
        # lev2 was cropped by an earlier run; maptrim's label has no Minimum/MaximumLatitude, and a
        # cropped cube cannot be re-cropped to a larger box anyway. Keep the recorded crop.
        c = tuple(float(x) for x in marker.read_text().strip().split(","))
        log.info("lev2 already cropped to %s (marker); keeping it", c)
        return c
    cmin, cmax = float(mg["MinimumLatitude"]), float(mg["MaximumLatitude"])
    cwest, ceast = float(mg["MinimumLongitude"]), float(mg["MaximumLongitude"])
    mnla, mxla, mnlo, mxlo = bbox
    if int(mg.get("LongitudeDomain", 360)) == 360:
        mnlo, mxlo = mnlo % 360, mxlo % 360
        if mnlo > mxlo:
            log.warning("crop bbox crosses the 0/360 seam; not cropping"); return None
    c = (max(mnla, cmin), min(mxla, cmax), max(mnlo, cwest), min(mxlo, ceast))
    if c[0] >= c[1] or c[2] >= c[3]:
        raise PipelineError("crop_empty", f"crop bbox {bbox} does not overlap cube {cmin,cmax,cwest,ceast}")
    # The label still has MinimumLatitude, so this lev2 is a fresh cam2map output and must be cropped, even if
    # a marker from an earlier run matches (2.1.1 returned early here and left a rerun's lev2 uncropped).
    marker = p.f(".lev2.cropped")
    want = ",".join(f"{x:.4f}" for x in c)
    # 2.2.0: keep the uncropped strip; thm_post_process.dv needs its edges and corners (step_canonical).
    full_tmp = p.f(".lev2full.partial.cub")
    shutil.copyfile(p.lev2, full_tmp)
    full_tmp.replace(p.lev2full)
    tmp = p.f(".crop.partial.cub")
    if tmp.exists():
        tmp.unlink()
    run(["maptrim", f"from={p.lev2}", f"to={tmp}", "mode=CROP",
         f"minlat={c[0]}", f"maxlat={c[1]}", f"minlon={c[2]}", f"maxlon={c[3]}"], env)
    tmp.replace(p.lev2)
    marker.write_text(want + "\n")
    return c


def ensure_lev2full(p: Paths, env: dict) -> str:
    """The uncropped lev2 for post-processing; re-projected from lev1 if a run stopped after the crop."""
    if p.lev2full.exists():
        return "exists"
    atomic_isis(lambda t: ["cam2map", f"from={p.lev1}", f"to={t}"], p.lev2full, env)
    return "reprojected"


def camera_rectified(p: Paths, src: Path, env: dict) -> tuple[Path, list[float], float]:
    """`src` rectified at the camera model's row tilt at mid-strip. Returns (HDF5 file, tilts top to bottom, tilt used)."""
    import camera_rectify as cr
    try:
        tilts = cr.camera_tilt(p.lev1, src, env)
        angle = tilts[len(tilts) // 2]
        cube = np.stack([read_isis_band(src, b + 1) for b in range(len(cube_filters(src)))]).astype(np.float32)
        cube = np.where(np.isfinite(cube) & (cube > -1), cube, np.float32(cr.NULL))   # thm_post_process.dv's null rule
        out = p.f("_rectified.h5")
        cr.write_struct(out, cr.rectify(cube, angle))
    except ValueError as e:
        raise PipelineError("post_process_failed", f"rectify at the camera tilt: {e}") from e
    return out, tilts, angle


def step_canonical(p: Paths, env: dict, mode: str, cropped: bool = False) -> dict:
    """<id>.cub = radiance cube read by themis_correct. RDR mode: exact copy, no scaling.

    Runbook mode (2.2.0): thm_post_process.dv (rectify -> deplaid -> arc -> destreak) runs on the full
    projected strip, because rectify needs the strip's edges and corners, and its output is cropped to the
    lev2 grid by pixel offset. Gates: failure messages in the davinci output, an output equal to the input
    in bands 3-9, or a grid different from the lev2 fail the scene as post_process_failed / grid_mismatch.

    thm.rectify() returns a zero angle for strips whose rows tilt the other way (camera_rectify.py). Those scenes,
    and only those, are rectified at the camera model's tilt instead; the remaining steps are unchanged. Recorded
    in the manifest as rectify = "camera" (otherwise "corners") with the angle."""
    if p.canonical.exists():
        return {"status": "exists"}
    tmp = p.f(".canon.partial.cub")
    if mode == "rdr":
        shutil.copyfile(p.lev2, tmp)          # SMB share: no symlinks
        tmp.replace(p.canonical)
        return {"status": "done", "source": "lev2"}
    renv = runbook_env(env)
    src = p.lev2
    if cropped:
        ensure_lev2full(p, env)
        src = p.lev2full
    if p.ppfull.exists():
        p.ppfull.unlink()
    out = run(["davinci", "-q", "-f", str(runbook_script(renv, "thm_post_process.dv", p.workdir)),
               f"from={src}", f"to={p.ppfull}"], renv, cwd=p.workdir, check=False)
    errs = post_process_errors(out)
    rect = {"rectify": "corners"}
    if "Cannot rectify" in errs:
        h5, tilts, angle = camera_rectified(p, src, env)
        rect = {"rectify": "camera", "rectify_angle": round(angle, 3), "camera_tilts": [round(t, 3) for t in tilts]}
        log.warning("thm.rectify found a zero tilt; using the camera tilt %.2f deg", angle)
        p.ppfull.unlink(missing_ok=True)
        try:
            out = run(["davinci", "-q", "-f",
                       str(runbook_script(renv, "thm_post_process.dv", p.workdir, rectified=h5)),
                       f"from={src}", f"to={p.ppfull}"], renv, cwd=p.workdir, check=False)
        finally:
            h5.unlink(missing_ok=True)
        errs = post_process_errors(out)
    if errs:
        raise PipelineError("post_process_failed", f"thm_post_process.dv on {src.name}: {errs}")
    if "__returncode__=0" not in out or not p.ppfull.exists():
        raise PipelineError("post_process_failed", f"thm_post_process.dv on {src.name} exited non-zero or wrote nothing")
    offset = None
    if cropped:
        if map_corner(p.ppfull)[3:] != map_corner(src)[3:]:
            raise PipelineError("grid_mismatch", f"{p.ppfull.name} {map_corner(p.ppfull)[3:]} vs {src.name} {map_corner(src)[3:]}")
        offset = pixel_offset(src, p.lev2)
        ns, nl = map_corner(p.lev2)[3:]
        crop_by_offset(p.ppfull, tmp, *offset, ns, nl, env)
    else:
        p.ppfull.replace(tmp)
    if pixel_offset(p.lev2, tmp) != (0, 0) or map_corner(tmp)[3:] != map_corner(p.lev2)[3:]:
        raise PipelineError("grid_mismatch", f"post-processed grid {map_corner(tmp)} vs lev2 {map_corner(p.lev2)}")
    check_post_process_changed(p.lev2, tmp)
    frac = removed_fraction(p.lev2, tmp)
    tmp.replace(p.canonical)
    for f in (p.ppfull, p.lev2full):
        if f.exists():
            f.unlink()
    # arc() uses 50x50 boxes past the first 300 lines and 50 columns, > 225 K, Tmax SD > 3 K. Short or thermally
    # uniform scenes have none; it then removes nothing ("Unable to attempt automatic correction!"). Not a failure
    # of the method as published, but the additive radiance stays in: recorded here and as a QA warning.
    arc_applied = "Unable to attempt automatic correction" not in out
    return {"status": "done", "source": src.name, "offset": list(offset) if offset else None, "removed_fraction": frac,
            "arc_applied": arc_applied, **rect}


TES_SERVICE = "http://app-davinci.mars.asu.edu/Davinci/PSQLQueryTool"


def tes_service_up(timeout: float = 30.0) -> bool:
    """themis_tes_overlay returns an empty result, not null, when the ASU TES service is down, which
    would be recorded as no_tes_footprints. Any HTTP answer counts as up."""
    import urllib.error
    import urllib.request
    try:
        urllib.request.urlopen(TES_SERVICE, timeout=timeout).close()
        return True
    except urllib.error.HTTPError:
        return True
    except Exception:
        return False


TES_QUERY = "http://app-davinci.mars.asu.edu//Davinci/PSQLTESQueryTool"


# themis_tes_overlay's default footprint filters (atm_steps/themis_tes_overlay.dav); albedo comes from the caller.
OVERLAY_FILTERS = dict(ock_start=1583, ock_end=7000, emission=10, incidence=80, temperature=255,
                       dust=0.15, waterice=0.08)


def _asu_get(base: str, query: str, timeout: float) -> str:
    import urllib.parse
    import urllib.request
    url = base + "?" + urllib.parse.urlencode({"queryString": query, "displayHeader": 1})
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return r.read(1 << 20).decode("utf-8", "replace")


def overlay_count_query(outline: str, minlat: float, maxlat: float, albedo: float) -> str:
    """count(*) with exactly the WHERE clause themis_tes_overlay sends."""
    f = OVERLAY_FILTERS
    return (f"select count(*) from tes_4_jmars where ST_contains('{outline}',fp) "
            f"and orbit_counter_keeper>{f['ock_start']} and orbit_counter_keeper<{f['ock_end']} "
            f"and latitude between {min(minlat, maxlat):f} and {max(minlat, maxlat):f} "
            f"and emission<{f['emission']:f} and incidence<{f['incidence']:f} and tot_dust<{f['dust']:f} "
            f"and tot_ice<{f['waterice']:f} and lambert_albedo<{albedo:f} and target_temperature>{f['temperature']:f}")


def tes_db_error(stem: str, minlat: float, maxlat: float, albedo: float, timeout: float = 300.0) -> str | None:
    """Rerun the overlay's own TES query as a count. The ASU service answers database failures with
    HTTP 200 and a 'SQL Error: ...' body, which themis_tes_overlay reads as zero rows. Returns the error
    text, or None if the query answered (a true zero then means no footprints pass the filters).

    Until 2026-12-02 this probe counted a latitude band with no other filter. Since 2026-11-23 that full
    scan hits a damaged block in ASU's tes_4_jmars ('could not read block 2175479 ... Input/output
    error', still present 2026-12-02), so the probe reported a database error for every scene, while
    the overlay's query (spatial and orbit filters) still answers. Only called when a scene came back
    with no footprints or no _tes.hdf."""
    try:
        body = _asu_get(TES_SERVICE, f"select pgis_outline from thmteam.pgisgeom where file_id='{stem}'", timeout)
    except Exception as e:                            # unreachable or timed out: not a real "none"
        return f"THEMIS outline query failed: {type(e).__name__}: {e}"
    lines = [ln.strip() for ln in body.strip().splitlines() if ln.strip()]
    if "SQL Error" in body or len(lines) < 2:
        return f"THEMIS outline query failed: {lines[0][:200] if lines else 'empty answer'}"
    outline = lines[1]
    try:
        body = _asu_get(TES_QUERY, overlay_count_query(outline, minlat, maxlat, albedo), timeout)
    except Exception as e:
        return f"TES query failed: {type(e).__name__}: {e}"
    return body.strip().splitlines()[0][:200] if "SQL Error" in body or "ERROR" in body else None


MIN_ATM_FOOTPRINTS = 5            # below this, a trimmed latitude window is retried over the full outline


def tes_hdf_ok(path: Path) -> bool:
    """True if themis_correct left a usable <id>_tes.hdf: it opens, `surf` has at least one finite positive
    band-9 pixel, and `atm` has at least one footprint finite in THEMIS bands 3-9 (bands 1-2 are null in
    padded 8-band scenes, see pad_bands).

    Until 2026-12-03 this was a size test (> 0.5 MB). themis_correct compresses its output, so small crops
    write complete files of 170-450 KB; I49645005, I49324007, I41123006, I26258004 and I33906002 failed
    atm_empty with full `surf` cubes and 8-14 valid footprints, and I24864005 (padded 8-band) with 62."""
    import h5py
    if not path.exists() or path.stat().st_size == 0:
        return False
    try:
        with h5py.File(path, "r") as h:
            if "surf" not in h or "atm" not in h:
                return False
            surf, atm = h["surf"], h["atm"][()]
            if surf.ndim != 3 or surf.shape[0] < 9 or atm.ndim != 3:
                return False
            b9 = surf[8]
            if not np.any(np.isfinite(b9) & (b9 > 0)):
                return False
            return bool(np.isfinite(atm[2:9]).all(axis=0).any())
    except (OSError, KeyError, ValueError):
        return False


def step_atm(p: Paths, env: dict, minlat: float, maxlat: float, albedo: float) -> dict:
    """TES overlay + themis_correct. If a trimmed latitude window (anything but -90..90) leaves fewer than
    MIN_ATM_FOOTPRINTS footprints, retry once over the whole image outline (the overlay's ST_contains
    already limits footprints to the image). Added 2026-12-02: I33195002 and I34767005 have 39 and 21
    footprints over the outline but 3 and 4 inside the batch's 0.5° end margins, and failed as atm_empty.
    Fixed 2026-12-17: the retry also required tes_hdf_ok() to fail, which a file with 1-4 footprints passes
    since the content check of 2026-12-03, so those scenes failed again (I33195002, I34767005, I48983003)."""
    res = _step_atm_once(p, env, minlat, maxlat, albedo)
    if res.get("retry_full_outline"):
        log.info("%s: %s TES footprints in lat %.3f..%.3f; retrying over the full outline",
                 p.stem, res.get("n_tes_footprints"), minlat, maxlat)
        for f in (p.tes_hdf, p.tesover):             # else the retry would reuse the trimmed run's files
            f.unlink(missing_ok=True)
        full = _step_atm_once(p, env, -90.0, 90.0, albedo, allow_retry=False)
        full["lat_window"] = f"full outline (trimmed {minlat:.3f}..{maxlat:.3f} gave {res.get('n_tes_footprints')})"
        return full
    return res


def _step_atm_once(p: Paths, env: dict, minlat: float, maxlat: float, albedo: float, allow_retry: bool = True) -> dict:
    if tes_hdf_ok(p.tes_hdf):
        return {"skipped": "exists"}
    if not tes_service_up():
        raise PipelineError("tes_query_failed", f"ASU TES service unreachable ({TES_SERVICE}); retry later")
    for name in ("PDART_mineral_library.hdf", "TES_atmlib.hdf", "themis_tes_overlay.dav", "themis_correct.dav"):
        if not (ATM_STEPS_DIR / name).exists():
            raise PipelineError("env", f"missing {ATM_STEPS_DIR / name}")
    script = Path(__file__).parent / "themis_atm_correct.dv"
    out = run(["davinci", "-q", "-f", str(script), f"id={p.stem}", f"workdir={p.workdir}",
               f"minlib={ATM_STEPS_DIR / 'PDART_mineral_library.hdf'}",
               f"atmlib={ATM_STEPS_DIR / 'TES_atmlib.hdf'}",
               f"tes_overlay={ATM_STEPS_DIR / 'themis_tes_overlay.dav'}",
               f"atm_correct={ATM_STEPS_DIR / 'themis_correct.dav'}",
               f"minlat={minlat}", f"maxlat={maxlat}", f"albedo={albedo}"], env, cwd=p.workdir, check=False)
    # Parse the specific failure reason before looking at the exit code.
    nfp = re.findall(r"TES footprints overlapping image:\s*(\d+)", out)
    info = {"n_tes_footprints": int(nfp[-1]) if nfp else None}
    if "returned null" in out:
        raise PipelineError("tes_query_failed", "themis_tes_overlay returned null (ASU TES service?)")
    empty = bool(re.search(r"no TES footprints overlap", out)) or info["n_tes_footprints"] == 0
    trimmed = (minlat, maxlat) != (-90.0, 90.0)
    if allow_retry and trimmed and (info["n_tes_footprints"] or 0) < MIN_ATM_FOOTPRINTS:
        return dict(info, retry_full_outline=True)
    ok = tes_hdf_ok(p.tes_hdf)
    if empty or not ok:
        err = tes_db_error(p.stem, minlat, maxlat, albedo)   # an ASU database fault looks like zero footprints
        if err:
            raise PipelineError("tes_query_failed", f"ASU TES database error, retry later: {err}")
    if empty:
        raise PipelineError("no_tes_footprints", "no TES footprints pass the overlay filters")
    if not ok:
        rc = re.search(r"__returncode__=(-?\d+)", out)
        raise PipelineError("atm_empty", f"{p.tes_hdf.name} missing, unreadable, or without valid surf/atm (davinci exit {rc.group(1) if rc else '?'})")
    return info


def step_emissivity(p: Paths, env: dict) -> str:
    """<id>_emiss.hdf: THEMIS emissivity E for every pixel, as computed inside themis_correct."""
    import h5py
    with h5py.File(p.tes_hdf, "r") as f:
        if "emiss" in f:
            return "exists (in _tes.hdf)"
    if p.emiss_hdf.exists() and p.emiss_hdf.stat().st_size > 100_000:
        return "exists"
    script = Path(__file__).resolve().parent / "themis_emissivity_full.dv"
    run(["davinci", "-q", "-f", str(script), f"id={p.stem}", f"workdir={p.workdir}"], env, cwd=p.workdir)
    if not p.emiss_hdf.exists():
        raise PipelineError("command_failed", "themis_emissivity_full.dv produced no output")
    return "done"


def step_regional_atm(p: Paths, window_deg: float, min_footprints: int, height_km: float = 0.0) -> dict:
    """Replace themis_correct's per-footprint surf by the regional-atmosphere surf (regional_atm.py)."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import regional_atm
    if not p.tesover.exists():
        raise PipelineError("atm_empty", f"missing {p.tesover.name}")
    res = regional_atm.apply(p.tes_hdf, p.emiss_hdf, p.tesover, p.lev2, window_deg, min_footprints,
                             height_scale_km=height_km or None)
    if p.emiss_hdf.exists():
        p.emiss_hdf.unlink()                  # now stored (compressed) inside _tes.hdf
    if res.get("valid_px_regional", 1) == 0:
        raise PipelineError("atm_empty", "regional atmosphere left no valid pixels (too few footprints?)")
    return res


def step_qa(p: Paths) -> dict:
    """Coverage and emissivity sanity of the corrected cube. Needs h5py."""
    try:
        import h5py
    except ImportError:
        raise PipelineError("env", "h5py is required for QA: `pip install h5py` in the isis env")
    with h5py.File(p.tes_hdf, "r") as h:
        surf = h["surf"][()]
    valid = np.isfinite(surf[8]) & (surf[8] > 0)
    cov = float(valid.mean())
    if valid.sum() == 0:
        raise PipelineError("atm_empty", "corrected cube has no valid pixels")
    meds = [float(np.median(surf[b][valid])) for b in range(9)]
    em = surf[2:9][:, valid]                          # THEMIS bands 3-9
    out_of_range = float(np.mean(np.any((em < 0.70) | (em > 1.05), axis=0)))
    qa = dict(surf_shape=list(surf.shape), coverage_fraction=round(cov, 4),
              band_medians=[round(m, 4) for m in meds], frac_pixels_out_of_range=round(out_of_range, 4))
    qa["warnings"] = []
    if cov < 0.01:
        qa["warnings"].append("coverage < 1%")
    if not all(0.85 <= m <= 1.02 for m in meds[2:9]):
        qa["warnings"].append("band-median emissivity outside 0.85-1.02")
    if out_of_range > 0.2:
        qa["warnings"].append(">20% of pixels outside 0.70-1.05")
    return qa


def step_georef(p: Paths, surf_shape: list | None):
    """Small sidecar so extraction works after lev2 is deleted."""
    import rasterio
    with rasterio.open(str(p.lev2)) as src:
        g = dict(width=src.width, height=src.height, transform=list(src.transform)[:6],
                 crs_wkt=src.crs.to_wkt() if src.crs else None)
    if surf_shape and (surf_shape[1] != g["height"] or surf_shape[2] != g["width"]):
        raise PipelineError("shape_mismatch", f"surf {surf_shape} vs lev2 ({g['height']},{g['width']})")
    p.georef.write_text(json.dumps(g, indent=2))


def supersede(p: Paths, old_version: str) -> list[str]:
    """Move an earlier version's products to <workdir>/superseded_<version>/ so they are neither reused nor lost.

    Every step skips work whose output exists (lev2, the cropped marker, <id>.cub, _tes.hdf, the emissivity), so
    a rerun at a new version would otherwise carry the old radiance and atmosphere through under the new version
    number. lev1 does not depend on the version and is kept."""
    keep = {p.lev1.name, p.manifest.name}
    moved = []
    dest = p.workdir / f"superseded_{old_version}"
    for f in sorted(p.workdir.glob(f"{p.stem}*")) + sorted(p.workdir.glob(f"tesover_{p.stem}*")):
        if f.is_file() and f.name not in keep:
            dest.mkdir(exist_ok=True)
            f.replace(dest / f.name)
            moved.append(f.name)
    return moved


def cleanup(p: Paths):
    for f in [p.lev1, p.lev2, p.lev2full, p.ppfull, p.canonical, p.emiss_hdf, p.f("_rematm.envi"), p.f("_rematm.envi.ers")]:
        if f.exists():
            f.unlink()


# ----------------------------------------------------------------------------- driver
def process(src: Path, workdir: Path, *, ingest: str = "rdr", allow_uncalibrated_edr: bool = False,
            index_t: tuple[float | None, float | None] = (None, None), gate_tol: float = 15.0,
            atm_minlat: float = -90.0, atm_maxlat: float = 90.0, atm_albedo: float = 0.25,
            atm_mode: str = "regional", atm_window_deg: float = 1.0, atm_min_footprints: int = 5,
            atm_height_km: float = ATM_HEIGHT_KM, crop_bbox=None, map_template: Path | None = None, keep_intermediates: bool = False,
            rdr_dir: Path | None = None) -> dict:
    workdir.mkdir(parents=True, exist_ok=True)
    p = Paths.build(src.resolve(), workdir.resolve())
    man = Manifest.load_or_new(p.manifest)
    if man.data.get("status") == "ok" and man.data.get("pipeline_version") == PIPELINE_VERSION:
        log.info("%s already ok (v%s) — skipping", p.stem, PIPELINE_VERSION)
        return man.data
    old_version = man.data.get("pipeline_version")
    superseded = supersede(p, old_version) if old_version and old_version != PIPELINE_VERSION else []
    if superseded:
        log.info("%s: moved %d products of v%s to superseded_%s/", p.stem, len(superseded), old_version, old_version)
        man.data = {"steps": {}, "superseded": {"version": old_version, "files": superseded}}
    man.data.update(scene=p.stem, pipeline_version=PIPELINE_VERSION, ingest_mode=ingest,
                    started=dt.datetime.now().isoformat(timespec="seconds"), status="running",
                    params=dict(atm_minlat=atm_minlat, atm_maxlat=atm_maxlat, atm_albedo=atm_albedo,
                                atm_mode=atm_mode, atm_window_deg=atm_window_deg,
                                atm_min_footprints=atm_min_footprints, atm_height_scale_km=atm_height_km,
                                crop_bbox_requested=crop_bbox, gate_tol_K=gate_tol,
                                index_T=index_t, map_template=str(map_template) if map_template else None),
                    error=None)
    man.save()

    def timed(name, fn, *a, **kw):
        t0 = time.time(); man.step(name, status="running", start=dt.datetime.now().isoformat(timespec="seconds"))
        res = fn(*a, **kw)
        man.step(name, status="ok", seconds=round(time.time() - t0, 1), result=res)
        return res

    try:
        env = ensure_env()
        if ingest == "rdr":
            ptype = product_type(p.src)
            man.data["input"] = dict(path=str(p.src), product_type=ptype, md5=md5(p.src), bytes=p.src.stat().st_size)
            if ptype == "EDR" and not allow_uncalibrated_edr:
                raise PipelineError("bad_input", "EDR input is uncalibrated raw DN; use the RDR. (To reproduce v1, run themis_pipeline_legacy_edr.py.)")
        timed("ingest", step_ingest, p, env, ingest, rdr_dir)
        man.data["filters"] = timed("band_check", check_filters, p.lev1)
        if ingest == "rdr":
            timed("units_gate_lev1", units_gate, p.lev1, *index_t, gate_tol)
        timed("spiceinit", step_spiceinit, p, env)
        timed("cam2map", step_cam2map, p, env, map_template)
        applied = timed("crop", step_crop, p, env, None if map_template else crop_bbox)
        man.data["params"]["crop_bbox_applied"] = applied
        canon = timed("canonical", step_canonical, p, env, ingest, applied is not None)
        timed("pad_bands", pad_to_ten_bands, p.canonical)
        icpt = timed("intercept_qa", lambda: {"lev2": additive_intercept(p.lev2),
                                              "canonical": additive_intercept(p.canonical)})
        timed("units_gate_canonical", units_gate, p.canonical, *index_t, gate_tol)
        timed("atm_correct", step_atm, p, env, atm_minlat, atm_maxlat, atm_albedo)
        if atm_mode == "regional":
            timed("emissivity", step_emissivity, p, env)
            timed("regional_atm", step_regional_atm, p, atm_window_deg, atm_min_footprints, atm_height_km)
        qa = timed("qa", step_qa, p)
        high = {f: r for f, r in icpt["canonical"]["ratio"].items() if 4 <= f <= 8 and r >= 0.01}
        if high:
            qa["warnings"].append(f"additive-radiance intercept >= 0.01 in filters {high}")
        if canon.get("arc_applied") is False:
            qa["warnings"].append("arc() found no usable 50x50 boxes; constant radiance not removed")
        man.data["qa"] = qa
        timed("georef", step_georef, p, qa.get("surf_shape"))
        if not keep_intermediates:
            timed("cleanup", cleanup, p)
        man.data["status"] = "ok"              # QA warnings, if any, are recorded in man.data["qa"]
    except PipelineError as e:
        log.error("%s: %s", e.status, e)
        man.data.update(status=e.status, error=str(e))
    except Exception as e:                      # unexpected: record, do not hide
        log.exception("unexpected failure")
        man.data.update(status="unexpected_error", error=repr(e))
    for s in man.data.get("steps", {}).values():
        if s.get("status") == "running":
            s["status"] = "failed"
    man.data["finished"] = dt.datetime.now().isoformat(timespec="seconds")
    man.save()
    return man.data


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("src", type=Path, help="THEMIS IR RDR .QUB (or scene id with --ingest runbook)")
    ap.add_argument("--workdir", type=Path, required=True)
    ap.add_argument("--ingest", choices=["rdr", "runbook"], default="rdr")
    ap.add_argument("--allow-uncalibrated-edr", action="store_true", help="legacy reproduction only")
    ap.add_argument("--index-csv", type=Path, help="CSV with scene,idx_T22,idx_T23 (from download_rdrs.py)")
    ap.add_argument("--gate-tol", type=float, default=15.0)
    ap.add_argument("--atm-minlat", type=float, default=-90.0)
    ap.add_argument("--atm-maxlat", type=float, default=90.0)
    ap.add_argument("--atm-albedo", type=float, default=0.25)
    ap.add_argument("--atm-mode", choices=["regional", "footprint"], default="regional",
                    help="regional (default): one transmittance per image row from the TES footprints within "
                         "--atm-window-deg of latitude; footprint: themis_correct's per-footprint result")
    ap.add_argument("--atm-window-deg", type=float, default=1.0)   # 3.0 before 2026-12-02
    ap.add_argument("--atm-min-footprints", type=int, default=5)
    ap.add_argument("--atm-height-km", type=float, default=ATM_HEIGHT_KM,
                    help="scale height of the regional atmosphere's height term, km (0 = row-only; "
                         "default since 2026-12-02 from the P2h leave-orbit-out rule)")
    ap.add_argument("--crop", type=float, nargs=4, metavar=("MINLAT", "MAXLAT", "MINLON", "MAXLON"))
    ap.add_argument("--map-template", type=Path, help="match an existing lev2 grid (validation)")
    ap.add_argument("--keep-intermediates", action="store_true")
    ap.add_argument("--rdr-dir", type=Path, default=Path(os.environ["THEMIS_RDR_DIR"]) if os.environ.get("THEMIS_RDR_DIR") else None,
                    help="--ingest runbook: stage <rdr-dir>/<id>RDR.QUB for thm_pre_process instead of downloading it from ASU "
                         "(default $THEMIS_RDR_DIR)")
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)-7s %(message)s")
    t = (None, None)
    if a.index_csv and a.index_csv.exists():
        import pandas as pd
        idx = pd.read_csv(a.index_csv).set_index("scene")
        sid = Paths.build(a.src, a.workdir).stem
        if sid in idx.index:
            t = (float(idx.at[sid, "idx_T22"]), float(idx.at[sid, "idx_T23"]))
    res = process(a.src, a.workdir, ingest=a.ingest, allow_uncalibrated_edr=a.allow_uncalibrated_edr,
                  index_t=t, gate_tol=a.gate_tol, atm_minlat=a.atm_minlat, atm_maxlat=a.atm_maxlat,
                  atm_albedo=a.atm_albedo, atm_mode=a.atm_mode, atm_window_deg=a.atm_window_deg,
                  atm_min_footprints=a.atm_min_footprints, atm_height_km=a.atm_height_km, crop_bbox=tuple(a.crop) if a.crop else None,
                  map_template=a.map_template, keep_intermediates=a.keep_intermediates, rdr_dir=a.rdr_dir)
    print(json.dumps({k: res.get(k) for k in ("scene", "status", "error", "qa")}, indent=2, default=str))
    return 0 if res.get("status") == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())
