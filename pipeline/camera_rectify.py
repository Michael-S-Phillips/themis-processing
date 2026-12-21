#!/usr/bin/env python3
"""Rectify a projected THEMIS IR strip at the row tilt given by the camera model.

davinci's thm.rectify() takes the row tilt from two corner pixels of band 1 and assumes the strip is close to a
rotated rectangle: side lean and row tilt of opposite sign. Scenes taken with the spacecraft turned the other way
(all of ours between orbits 15879 and 16540) have rows tilted about -8.5 deg instead of +3 to +6 deg. Both "top
corners" then fall on the same row, the angle is exactly zero, and thm_post_process.dv stops.

camera_tilt() gets the tilt from the ground positions of the two ends of single image lines (campt). rectify() is
the shear of thm.rectify() (mod_thm.c, thm_rectify) with the angle given; at the same angle it returns the same
arrays. write_struct() stores them so that davinci can load them in place of thm.rectify()'s output, and
thm.reconstitute() undoes them as usual. Used by themis_pipeline.step_canonical only when thm.rectify() fails.
"""
from __future__ import annotations

import csv
import math
import re
import subprocess
import tempfile
from pathlib import Path

import numpy as np

NULL = -32768.0


def tilt_from_ends(x: np.ndarray, y: np.ndarray) -> np.ndarray:
    """Tilt (deg) of lines given the map samples x and rows y (down) of their two ends, shape (n, 2).
    Sign as in thm.rectify: positive when the right end is lower."""
    x, y = np.asarray(x, float), np.asarray(y, float)
    o = np.argsort(x, axis=1)
    x, y = np.take_along_axis(x, o, 1), np.take_along_axis(y, o, 1)
    return np.degrees(np.arctan2(y[:, 1] - y[:, 0], x[:, 1] - x[:, 0]))


def _mapping(cub: Path) -> dict:
    import pvl
    with open(cub, "rb") as fh:
        lab = fh.read(1 << 20).split(b"\x00")[0].decode("latin1", errors="replace")
    m = pvl.loads(lab)["IsisCube"]["Mapping"]
    if str(m["ProjectionName"]) != "Sinusoidal":
        raise ValueError(f"camera_tilt: projection {m['ProjectionName']}, expected Sinusoidal (cam2map default)")
    return {k: float(getattr(m[k], "value", m[k])) for k in
            ("EquatorialRadius", "CenterLongitude", "PixelResolution", "UpperLeftCornerX", "UpperLeftCornerY")}


def camera_tilt(lev1: Path, full: Path, env: dict, n: int = 5) -> list[float]:
    """Row tilt (deg) in the grid of `full` at n evenly spaced image lines of `lev1`, top of the map first."""
    with open(lev1, "rb") as fh:
        head = fh.read(1 << 20).split(b"\x00")[0].decode("latin1", errors="replace")
    ns, nl = (int(re.search(rf"\b{k}\s*=\s*(\d+)", head)[1]) for k in ("Samples", "Lines"))
    lines = np.unique(np.linspace(1, nl, n).round().astype(int))
    with tempfile.TemporaryDirectory() as d:
        pts, out = Path(d) / "pts.csv", Path(d) / "out.csv"
        pts.write_text("".join(f"{s},{l}\n" for l in lines for s in (1, ns)))
        r = subprocess.run(["campt", f"from={lev1}", "usecoordlist=true", f"coordlist={pts}", "coordtype=image",
                            f"to={out}", "format=flat"], env=env, capture_output=True, text=True, cwd=d)
        if r.returncode != 0 or not out.exists():
            raise ValueError(f"campt failed on {lev1.name}: {(r.stdout + r.stderr)[-300:]}")
        rows = list(csv.DictReader(open(out)))
    lat = np.radians([float(q["PlanetocentricLatitude"]) for q in rows])
    lon = np.array([float(q["PositiveEast360Longitude"]) for q in rows])
    m = _mapping(full)
    dlon = np.radians((lon - m["CenterLongitude"] + 180.0) % 360.0 - 180.0)
    x = (m["EquatorialRadius"] * dlon * np.cos(lat) - m["UpperLeftCornerX"]) / m["PixelResolution"]
    y = (m["UpperLeftCornerY"] - m["EquatorialRadius"] * lat) / m["PixelResolution"]
    x, y = x.reshape(-1, 2), y.reshape(-1, 2)
    t = tilt_from_ends(x, y)
    return [float(v) for v in (t if y[0].mean() < y[-1].mean() else t[::-1])]


def _fix_leftedge(left: np.ndarray, x: int, top: bool) -> None:
    """The first (last) 20 rows of the left edge forced onto the slope of rows 20-120, as in thm_rectify."""
    u, s = len(left), 1 if top else -1
    k = 0 if top else u - 1
    while left[k] == x - 1:
        k += s

    def skip(q):
        while 0 <= q < u and left[q] == x - 1:
            q += s
        if not 0 <= q < u:
            raise ValueError("rectify: strip too short to find its left edge")
        return q
    j, i = skip(k + 20 * s), skip(k + 120 * s)
    with np.errstate(all="ignore"):
        a1 = np.float32(left[i] - left[j]) / np.float32(i - j)
        for q in range(k, k + 21 * s, s):
            a2 = np.float32(left[i] - left[q]) / np.float32(i - q)
            if abs(1.0 - float(a2 / a1)) > 0.05:
                left[q] = int(np.float32(left[i]) - np.float32(i - q) * a1)


def rectify(cube: np.ndarray, angle: float, null: float = NULL) -> dict:
    """thm.rectify(cube, null=null) with the tilt `angle` (deg) given. cube: (band, row, column) float32.
    Returns data (band, row, column), leftedge, width (of the input) and angle, as thm.reconstitute() needs."""
    nz, y, x = cube.shape
    angle = np.float32(angle)
    shift = np.float32(math.tan(math.pi / 180.0 * float(angle)))
    if shift == 0:
        raise ValueError("rectify: zero tilt")
    lshift = int(x * abs(float(shift)) + 0.5) * (1 if shift > 0 else -1)
    if lshift == 0:
        raise ValueError("rectify: tilt below one row over the cube width")
    u = y + abs(lshift)
    col = np.arange(x)
    if lshift > 0:
        add = abs(lshift) - ((shift * col.astype(np.float32)).astype(np.float64) + 0.5).astype(int)
    else:
        add = (abs(float(shift)) * col + 0.5).astype(int)          # sheared row = row + add[column]
    left, right = np.full(u, x - 1), np.zeros(u, int)
    r, c = np.nonzero((cube != np.float32(null)).any(axis=0))
    np.minimum.at(left, r + add[c], c)
    np.maximum.at(right, r + add[c], c)
    width = int((right - left + 1).max())
    _fix_leftedge(left, x, top=True)
    _fix_leftedge(left, x, top=False)
    nx = np.arange(width)[None, :] + left[:, None]
    ok = (nx >= 0) & (nx < x)
    nu = np.arange(u)[:, None] - add[np.clip(nx, 0, x - 1)]
    ok &= (nu >= 0) & (nu < y)
    data = np.full((nz, u, width), np.float32(NULL), np.float32)
    for k in range(nz):
        v = cube[k][nu[ok], nx[ok]]
        data[k][ok] = np.where(v != np.float32(null), v, np.float32(NULL))
    return {"data": data, "leftedge": left.astype(np.int32), "width": x, "angle": float(angle)}


def write_struct(path: Path, r: dict) -> None:
    """HDF5 file that davinci's load() returns as the structure thm.rectify() gives."""
    import h5py
    with h5py.File(path, "w") as f:
        for name, v in (("data", r["data"].astype(">f4")), ("leftedge", r["leftedge"].reshape(1, -1, 1).astype(">i4")),
                        ("width", np.array([[[r["width"]]]], ">i4")), ("angle", np.array([[[r["angle"]]]], ">f4"))):
            d = f.create_dataset(name, data=v)
            d.attrs["dv_std"] = np.int32(1)
            d.attrs["org"] = np.int32(0)                           # BSQ
