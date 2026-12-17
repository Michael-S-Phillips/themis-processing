#!/usr/bin/env python3
"""Plain-assert tests for post-processing the full strip before the crop (v2.2.0, 2026-12-11).

    python pipeline/test_post_process.py                 # synthetic labels and cubes
    python pipeline/test_post_process.py --real DIR      # also DIR with I42367003.full.cub, pp_full.cub, ppfirst_crop.cub

Covers: pixel offset between two map grids (whole, fractional, outside), the crop-marker rerun bug,
post-process failure strings, the identical-output gate, the lev2full re-projection, the version, and the
additive-radiance intercept QA. Spec: docs/superpowers/specs/2026-12-10-post-process-before-crop-design.md.
"""
from __future__ import annotations

import argparse
import sys
import tempfile
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import themis_pipeline as tp  # noqa: E402

ULX, ULY, RES = -29974.436670557, -1639806.7227427, 97.636601532759


def label(path: Path, ulx=ULX, uly=ULY, res=RES, ns=623, nl=1887, minlat=True):
    lat = "    MinimumLatitude = -30.0\n    MaximumLatitude = -28.0\n    MinimumLongitude = 61.0\n    MaximumLongitude = 62.0\n" if minlat else ""
    path.write_text(
        "Object = IsisCube\n  Object = Core\n    Group = Dimensions\n"
        f"      Samples = {ns}\n      Lines = {nl}\n      Bands = 10\n    End_Group\n  End_Object\n"
        "  Group = Mapping\n    ProjectionName = Sinusoidal\n    CenterLongitude = 61.6\n"
        f"    UpperLeftCornerX = {ulx!r} <meters>\n    UpperLeftCornerY = {uly!r} <meters>\n"
        f"    PixelResolution = {res!r} <meters/pixel>\n    LongitudeDomain = 360\n{lat}"
        "  End_Group\nEnd_Object\nEnd\n")
    return path


def raises(status, fn, *a, **kw):
    try:
        fn(*a, **kw)
    except tp.PipelineError as e:
        assert e.status == status, (e.status, status, str(e))
        return str(e)
    raise AssertionError(f"expected PipelineError {status}")


# ----------------------------------------------------------------------------- Task 1
def test_pixel_offset_whole(d: Path):
    full = label(d / "full.cub")
    sub = label(d / "sub.cub", ulx=ULX + 82 * RES, uly=ULY - 5 * RES, ns=541, nl=1151, minlat=False)
    assert tp.pixel_offset(full, sub) == (82, 5)
    ulx, uly, res, ns, nl = tp.map_corner(full)
    assert (ns, nl) == (623, 1887) and abs(res - RES) < 1e-9 and abs(ulx - ULX) < 1e-6


def test_pixel_offset_davinci_rounding(d: Path):
    """A davinci-written label (6 significant figures, as I34359002: 104.365 vs 104.36516958336) is the same grid."""
    r = 104.36516958336
    full = label(d / "full.cub", ulx=-41262.77685463, uly=-2325445.6302318, res=r)
    sub = label(d / "dv.cub", ulx=float(f"{-41262.77685463:.6g}"), uly=float(f"{-2325445.6302318:.6g}"),
                res=float(f"{r:.6g}"))
    assert tp.pixel_offset(full, sub) == (0, 0)


def test_pixel_offset_fractional_raises(d: Path):
    full = label(d / "full.cub")
    sub = label(d / "sub.cub", ulx=ULX + 82.4 * RES, ns=541, nl=1151)
    raises("grid_mismatch", tp.pixel_offset, full, sub)


def test_pixel_offset_outside_raises(d: Path):
    full = label(d / "full.cub")
    raises("grid_mismatch", tp.pixel_offset, full, label(d / "wide.cub", ulx=ULX + 82 * RES, ns=700))
    raises("grid_mismatch", tp.pixel_offset, full, label(d / "left.cub", ulx=ULX - 2 * RES, ns=10))
    raises("grid_mismatch", tp.pixel_offset, full, label(d / "res.cub", res=RES * 1.01, ns=10, nl=10))


def _fake_run(calls):
    def run(cmd, env, **kw):
        calls.append([str(c) for c in cmd])
        for c in cmd[1:]:
            if str(c).startswith("to="):
                out = Path(str(c)[3:].split("+")[0])
                label(out, ns=541, nl=1151, minlat=False)
        return "__returncode__=0"
    return run


def test_crop_marker_ignored_for_fresh_lev2(d: Path):
    p = tp.Paths.build(Path("I42367003"), d)
    label(p.lev2)                                         # fresh cam2map output: has MinimumLatitude
    p.f(".lev2.cropped").write_text("-29.5604,-28.4000,61.2000,61.9000\n")
    calls, orig = [], tp.run
    tp.run = _fake_run(calls)
    try:
        c = tp.step_crop(p, {}, (-29.5604, -28.4, 61.2, 61.9))
    finally:
        tp.run = orig
    assert any(cmd[0] == "maptrim" for cmd in calls), calls
    assert c == (-29.5604, -28.4, 61.2, 61.9)
    assert p.lev2full.exists(), "uncropped lev2 must be kept as lev2full"
    assert "MinimumLatitude" in p.lev2full.read_text()


# ----------------------------------------------------------------------------- Task 2
def test_gate_strings(d: Path):
    assert tp.post_process_errors("all fine\n__returncode__=0") == []
    for s in ("Cannot rectify", "Cannot find the corners", "not a struct"):
        assert tp.post_process_errors(f"x\nERROR! {s} of the image\n") == [s]


def test_supersede_moves_stale_products(d: Path):
    """A 2.1.1 scene rerun at 2.2.0 must not reuse its cropped lev2, <id>.cub or _tes.hdf (review 2026-12-11)."""
    p = tp.Paths.build(Path("I40183004"), d)
    for f in (p.lev1, p.lev2, p.f(".lev2.cropped"), p.canonical, p.tes_hdf, p.tesover, p.georef, p.manifest):
        f.write_text("x")
    moved = tp.supersede(p, "2.1.1")
    assert p.lev1.exists() and p.manifest.exists()
    for f in (p.lev2, p.f(".lev2.cropped"), p.canonical, p.tes_hdf, p.tesover, p.georef):
        assert not f.exists() and (d / "superseded_2.1.1" / f.name).exists(), f.name
    assert len(moved) == 6, moved


def test_intercept_ignores_padded_filter(d: Path):
    """A padded partial-band cube (filter 6 all NULL) still gets an intercept for the filters it has."""
    rng = np.random.default_rng(3)
    T = 260 + 40 * rng.random((400, 30))
    data = np.stack([tp.planck(tp.FILTER_WL[f], T) / 1e4 for f in range(1, 11)])
    data[5] = tp.ISIS_NULL_F4
    r = tp.additive_intercept(_cube(d / "p.cub", data.astype("f4")))
    assert r["n_blocks"] == 2 and 6 not in r["ratio"] and 5 in r["ratio"], r


def test_arc_flag_in_source(d: Path):
    """step_canonical records arc_applied from arc()'s own message (I40183004, I15488004 had no usable boxes)."""
    import inspect
    src = inspect.getsource(tp.step_canonical)
    assert "Unable to attempt automatic correction" in src and "arc_applied" in src


def test_version(d: Path):
    assert tp.PIPELINE_VERSION == "2.2.0", tp.PIPELINE_VERSION


def _cube(path: Path, data: np.ndarray):
    """Real BandSequential ISIS cube (label + raw float32), readable by read_isis_band."""
    nb, nl, ns = data.shape
    lab = (
        "Object = IsisCube\n  Object = Core\n    StartByte = {sb}\n    Format = BandSequential\n"
        f"    Group = Dimensions\n      Samples = {ns}\n      Lines = {nl}\n      Bands = {nb}\n    End_Group\n"
        "    Group = Pixels\n      Type = Real\n      ByteOrder = Lsb\n      Base = 0.0\n      Multiplier = 1.0\n"
        "    End_Group\n  End_Object\n  Group = BandBin\n"
        f"    FilterNumber = ({', '.join(str(i) for i in range(1, nb + 1))})\n  End_Group\n"
        f"  Group = Mapping\n    UpperLeftCornerX = {ULX!r} <meters>\n    UpperLeftCornerY = {ULY!r} <meters>\n"
        f"    PixelResolution = {RES!r} <meters/pixel>\n  End_Group\nEnd_Object\nEnd\n")
    sb = 1 + len(lab.format(sb=0)) + 64
    txt = lab.format(sb=sb).encode()
    with open(path, "wb") as fh:
        fh.write(txt + b"\0" * (sb - 1 - len(txt)))
        fh.write(data.astype("<f4").tobytes())
    return path


def test_identical_output_fails(d: Path):
    rng = np.random.default_rng(1)
    data = (1e-4 * (1 + 0.1 * rng.random((10, 20, 15)))).astype("f4")
    a, b = _cube(d / "a.cub", data), _cube(d / "b.cub", data)
    raises("post_process_failed", tp.check_post_process_changed, a, b)
    data2 = data.copy(); data2[4] *= 0.9
    c = _cube(d / "c.cub", data2)
    tp.check_post_process_changed(a, c)                  # no raise
    f = tp.removed_fraction(a, c)
    assert abs(f[5] - 0.1) < 1e-3 and abs(f[3]) < 1e-6, f


def test_lev2full_reprojected_when_missing(d: Path):
    p = tp.Paths.build(Path("I42367003"), d)
    label(p.lev1)
    calls, orig = [], tp.run
    tp.run = _fake_run(calls)
    try:
        tp.ensure_lev2full(p, {})
    finally:
        tp.run = orig
    assert calls and calls[0][0] == "cam2map", calls
    assert any(c.startswith("to=") and "lev2full" in c for c in calls[0]), calls[0]
    assert p.lev2full.exists()


# ----------------------------------------------------------------------------- Task 3
def test_intercept_recovers_additive(d: Path):
    rng = np.random.default_rng(2)
    nl, ns = 600, 40
    T = 260 + 40 * rng.random((nl, ns))
    wl = tp.FILTER_WL
    data = np.zeros((10, nl, ns))
    for f in range(1, 11):
        B = tp.planck(wl[f], T)                          # W m-2 sr-1 um-1
        # filter 9 at emissivity 1 sets Tmax = T; filter 5 carries an additive term of 5 % of median B
        L = {9: B, 5: 0.90 * B + 0.05 * np.median(B)}.get(f, 0.95 * B)
        data[f - 1] = L / 1e4                            # cube units W cm-2 sr-1 um-1
    r = tp.additive_intercept(_cube(d / "i.cub", data.astype("f4")))
    assert r["n_blocks"] == 3, r
    assert abs(r["ratio"][5] - 0.05) < 0.005, r
    assert abs(r["ratio"][9]) < 0.005, r


# ----------------------------------------------------------------------------- real cubes
def check_real(d: Path):
    """Offset crop of the post-processed full strip equals the maptrim crop of the same cube (I42367003)."""
    import shutil
    env = tp.ensure_env()
    with tempfile.TemporaryDirectory(dir=Path.home()) as t:
        t = Path(t)
        s, l = tp.pixel_offset(d / "I42367003.full.cub", d / "ppfirst_crop.cub", tol=0.5)
        _, _, _, ns, nl = tp.map_corner(d / "ppfirst_crop.cub")
        out = t / "crop.cub"
        tp.crop_by_offset(d / "pp_full.cub", out, s, l, ns, nl, env)
        for f in (3, 5, 9):
            a = tp.read_isis_band(out, f, by_filter=True); b = tp.read_isis_band(d / "ppfirst_crop.cub", f, by_filter=True)
            assert a.shape == b.shape and np.array_equal(a, b, equal_nan=True), f
        assert tp.cube_filters(out) == list(range(1, 11))
        shutil.rmtree(t, ignore_errors=True)
    print("real-cube check ok:", d)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--real", type=Path)
    a = ap.parse_args()
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    failed = 0
    for t in tests:
        with tempfile.TemporaryDirectory() as d:
            try:
                t(Path(d)); print("ok  ", t.__name__)
            except Exception as e:                      # report every test, then exit non-zero
                failed += 1; print("FAIL", t.__name__, type(e).__name__, e)
    if a.real:
        check_real(a.real)
    print(f"{len(tests) - failed}/{len(tests)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
