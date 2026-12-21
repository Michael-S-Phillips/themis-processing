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


# ----------------------------------------------------------------------------- footprint retry
def test_retry_full_outline_with_readable_hdf(d):
    """3 footprints in the trimmed window leave a readable _tes.hdf (I34767005, I48983003, I33195002): the scene
    must still be retried over the full outline, and the retry must not reuse the trimmed run's files."""
    p = tp.Paths(d / "I00000001.QUB", d, "I00000001"); calls = []

    def fake_run(cmd, env, **kw):
        lat = [c for c in cmd if c.startswith("minlat=")][0]
        assert not p.tes_hdf.exists() and not p.tesover.exists(), "old files reused"
        calls.append(lat); p.tes_hdf.write_text("x"); p.tesover.write_text("x")
        return f"TES footprints overlapping image: {21 if lat == 'minlat=-90.0' else 3}"
    keep = tp.run, tp.tes_service_up, tp.tes_hdf_ok
    tp.run, tp.tes_service_up, tp.tes_hdf_ok = fake_run, lambda *a, **k: True, lambda f: f.exists()
    try:
        r = tp.step_atm(p, {}, -28.0, -27.2, 0.25)
    finally:
        tp.run, tp.tes_service_up, tp.tes_hdf_ok = keep
    assert calls == ["minlat=-28.0", "minlat=-90.0"], calls
    assert r["n_tes_footprints"] == 21 and "full outline" in r["lat_window"], r


# ----------------------------------------------------------------------------- rectify at the camera tilt
def _strip(tilt_deg, lean, nl=420, w=120, nb=3):
    """Synthetic strip: rows tilted by tilt_deg, side edges leaning by `lean` px per row; value = scan-line number."""
    t = np.tan(np.radians(tilt_deg)); ns = int(w + abs(lean) * nl + 20); ny = int(nl + abs(t) * ns + 20)
    yy, xx = np.mgrid[0:ny, 0:ns].astype(float)
    x0 = 10 + (abs(lean) * nl if lean < 0 else 0); y0 = 10 + (abs(t) * ns if t < 0 else 0)
    line = (yy - y0) - t * (xx - x0); samp = (xx - x0) - lean * line
    ok = (line >= 0) & (line < nl) & (samp >= 0) & (samp < w)
    return np.where(ok, 1 + np.floor(line), -32768).astype("f4")[None].repeat(nb, 0)


def test_rectify_makes_rows_flat(d):
    """Either sign of tilt, including the geometry thm.rectify cannot solve (tilt and lean both negative)."""
    import camera_rectify as cr
    for tilt, lean in ((4.0, -0.13), (-8.5, -0.13), (-8.5, 0.13)):
        r = cr.rectify(_strip(tilt, lean), tilt)
        v = np.where(r["data"][0] == -32768, np.nan, r["data"][0])[40:-40]
        v = v[np.isfinite(v).sum(1) > 50]
        spread = np.nanmax(v, 1) - np.nanmin(v, 1)
        assert len(v) > 250 and np.median(spread) <= 1 and spread.max() <= 2, (tilt, lean, len(v), spread.max())
        assert abs(r["data"].shape[2] - 120) < 25, r["data"].shape


def test_rectify_rejects_zero_tilt(d):
    import camera_rectify as cr
    try:
        cr.rectify(_strip(4.0, -0.13), 0.0)
    except ValueError:
        return
    raise AssertionError("zero tilt accepted")


def test_tilt_from_ends_sign(d):
    import camera_rectify as cr
    t = cr.tilt_from_ends([[0, 100], [100, 0]], [[10, 0], [0, 10]])
    assert np.allclose(t, [-np.degrees(np.arctan(0.1))] * 2), t


def _canonical_case(d, outputs):
    """step_canonical with davinci faked: outputs[i] = log text of run i. Returns (result or error, scripts)."""
    import camera_rectify as cr
    p = tp.Paths.build(Path("I15912002"), d); scripts = []
    data = np.full((10, 6, 8), 1e-3, "f4")
    for f in (p.lev2, p.lev2full):
        _cube(f, data)
    p.lev1.write_text("x")

    def fake_run(cmd, env, **kw):
        if cmd[0] != "davinci":
            raise AssertionError(cmd)
        scripts.append(Path(cmd[3]).read_text()); _cube(p.ppfull, data * 0.9); return outputs[len(scripts) - 1]
    lib = d / "lib"; (lib / "bin").mkdir(parents=True)
    (lib / "bin" / "thm_post_process.dv").write_text(tp.ASU_LIBRARY_SOURCE + "\n" + tp.RECTIFY_CALL + "\n")
    keep = tp.run, tp.runbook_env, tp.crop_by_offset, cr.camera_tilt, cr.rectify
    tp.run, tp.runbook_env = fake_run, lambda e: {"DV_LIB": str(lib)}
    tp.crop_by_offset = lambda src, dst, *a: dst.write_bytes(src.read_bytes())
    cr.camera_tilt = lambda *a, **k: [-8.6, -8.5, -8.4, -8.3, -8.2]
    cr.rectify = lambda cube, ang: {"data": cube, "leftedge": np.zeros(cube.shape[1], int), "width": cube.shape[2], "angle": ang}
    try:
        return tp.step_canonical(p, {}, "runbook", cropped=True), scripts, p
    except tp.PipelineError as e:
        return e, scripts, p
    finally:
        tp.run, tp.runbook_env, tp.crop_by_offset, cr.camera_tilt, cr.rectify = keep


def test_camera_tilt_only_after_zero_angle(d):
    ok, bad = "__returncode__=0", "Total y_shear angle is zero.  Cannot rectify.\nnot a struct\n__returncode__=0"
    for k in "abcd":
        (d / k).mkdir()
    r, scripts, _ = _canonical_case(d / "a", [ok])
    assert len(scripts) == 1 and tp.RECTIFY_CALL in scripts[0] and r["rectify"] == "corners", r
    r, scripts, p = _canonical_case(d / "b", [bad, ok])
    assert len(scripts) == 2 and tp.RECTIFY_CALL not in scripts[1] and "load(" in scripts[1], scripts
    assert r["rectify"] == "camera" and r["rectify_angle"] == -8.4, r
    assert not list(p.workdir.glob("*rectified*")), "temporary struct left behind"
    r, scripts, _ = _canonical_case(d / "c", [bad, bad])
    assert r.status == "post_process_failed" and len(scripts) == 2, r
    r, scripts, _ = _canonical_case(d / "d", ["Cannot find the corners\n__returncode__=0", ok])
    assert r.status == "post_process_failed" and len(scripts) == 1, "only the zero-angle failure is retried"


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
