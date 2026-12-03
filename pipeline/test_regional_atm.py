"""Plain-assert tests for regional_atm.py.  ~/anaconda3/envs/isis/bin/python pipeline/test_regional_atm.py [--scene DIR]

--scene DIR runs the end-to-end checks on a copy of a finished scene (DIR holds <id>_tes.hdf,
tesover_<id>.hdf and <id>.georef.json; the copy goes to a temporary directory, DIR is not modified).
"""
import shutil
import sys
import tempfile
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import regional_atm as ra  # noqa: E402


def synth(n=60, seed=0):
    rng = np.random.default_rng(seed)
    lat = rng.uniform(-45.5, -44.5, n)
    z = rng.uniform(-3000, 3000, n)
    shape = np.linspace(0.05, 0.2, 9)
    return lat, z, shape


def test_height_off_limit_matches_row_only():
    lat, z, shape = synth()
    atm = shape[None] * (1 + 0.05 * np.random.default_rng(1).normal(size=(len(lat), 9)))
    rows = np.linspace(-45.4, -44.6, 50)
    T = ra.regional_transmittance(atm, lat, rows, 1.0, 5)
    A, zr = ra.regional_atm_height(atm, lat, z, rows, 1.0, 5, 1e9)
    assert np.allclose(np.exp(-A), T, rtol=1e-6), np.nanmax(np.abs(np.exp(-A) - T))
    assert np.all(np.isfinite(zr))


def test_height_recovers_exponential_column():
    """atm_i = a0 * exp(-z_i/H): A_ref * exp(-(z - z_ref)/H) must give a0 * exp(-z/H) at any z."""
    lat, z, shape = synth()
    H = 11.0
    atm = shape[None] * np.exp(-z / (1000 * H))[:, None]
    rows = np.array([-45.0])
    A, zr = ra.regional_atm_height(atm, lat, z, rows, 1.0, 5, H)
    for zp in (-4000.0, 0.0, 2500.0):
        got = A[:, 0] * np.exp(-(zp - zr[0]) / (1000 * H))
        assert np.allclose(got, shape * np.exp(-zp / (1000 * H)), rtol=1e-9)


def test_height_drops_footprints_without_elevation_and_bad_atm():
    lat, z, shape = synth(n=8)
    atm = np.tile(shape, (8, 1))
    z[:3] = np.nan
    atm[3, 4] = np.inf
    A, zr = ra.regional_atm_height(atm, lat, z, np.array([-45.0]), 1.0, 5, 11.0)
    assert np.isnan(A).all() and np.isnan(zr).all()     # only 4 usable footprints < 5
    A, zr = ra.regional_atm_height(atm, lat, z, np.array([-45.0]), 1.0, 4, 11.0)
    assert np.isfinite(A).all()


def test_partial_band_observation():
    lat, z, shape = synth()
    atm = np.tile(shape, (len(lat), 1)); atm[:, :2] = np.nan
    A, _ = ra.regional_atm_height(atm, lat, z, np.array([-45.0]), 1.0, 5, 11.0)
    assert np.isnan(A[:2]).all() and np.isfinite(A[2:]).all()


def test_dem_landmarks_and_longitude_convention():
    D = ra.Dem()
    olympus = D.sample_ll(np.array([226.2, -133.8]), np.array([18.65, 18.65]))
    assert abs(olympus[0] - olympus[1]) < 1e-3 and olympus[0] > 15000, olympus
    hellas = D.sample_ll(np.array([70.5]), np.array([-42.4]))
    assert hellas[0] < -10000, hellas


def scene_checks(scene_dir: Path):
    import h5py
    s = next(scene_dir.glob("I*_tes.hdf")).name[:9]
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        for n in (f"{s}_tes.hdf", f"tesover_{s}.hdf", f"{s}.georef.json"):
            shutil.copyfile(scene_dir / n, td / n)
        with h5py.File(td / f"{s}_tes.hdf", "r") as f:
            prod = f["surf"][()]; w = float(f.attrs["atm_window_deg"])
        args = (td / f"{s}_tes.hdf", None, td / f"tesover_{s}.hdf", td / f"{s}.georef.json", w, 5)
        r0 = ra.apply(*args, redo=True)
        with h5py.File(td / f"{s}_tes.hdf", "r") as f:
            off = f["surf"][()]
            assert float(f.attrs["atm_height_scale_km"]) == 0.0 and "elev" not in f
        assert np.array_equal(off, prod), "row-only redo must reproduce production"
        r1 = ra.apply(*args, redo=True, height_scale_km=20.0)
        with h5py.File(td / f"{s}_tes.hdf", "r") as f:
            on = f["surf"][()]; elev = f["elev"][()]; zr = f["z_ref"][()]
            assert float(f.attrs["atm_height_scale_km"]) == 20.0
        print("  valid px row-only", r0["valid_px_regional"], "height", r1["valid_px_regional"],
              "dz p10/p90 m", r1["dz_valid_p10_m"], r1["dz_valid_p90_m"])
        assert r1["valid_px_regional"] >= 0.99 * r0["valid_px_regional"]
        # pixel elevation grid against exact per-pixel sampling at random pixels
        from pyproj import Transformer
        h, w_, tr, crs = ra.grid_info(td / f"{s}.georef.json")
        rng = np.random.default_rng(0)
        rr, cc = rng.integers(0, h, 500), rng.integers(0, w_, 500)
        x, y = tr * (cc + 0.5, rr + 0.5)
        D = ra.Dem()
        X, Y = Transformer.from_crs(crs, D.crs, always_xy=True).transform(x, y)
        exact = D.sample_xy(X, Y)
        assert np.nanmax(np.abs(exact - elev[rr, cc])) <= 2, np.nanmax(np.abs(exact - elev[rr, cc]))
        # a pixel at the reference elevation is unchanged; above it surf is lower (less atmosphere removed)
        m = (off[8] > 0) & (on[8] > 0) & (off[4] > 0) & (on[4] > 0) & np.isfinite(off[4]) & np.isfinite(on[4])
        dz = elev - zr[:, None]
        ratio = np.log(on[4][m] / off[4][m])
        lo, hi = dz[m] < -300, dz[m] > 300
        if lo.any() and hi.any():
            print("  median ln(surf_h/surf) band 5: dz > +300 m", np.median(ratio[hi]), " dz < -300 m", np.median(ratio[lo]))
            assert np.median(ratio[hi]) < 0 < np.median(ratio[lo])
        print("  ok scene", s)


if __name__ == "__main__":
    for n, f in list(globals().items()):
        if n.startswith("test_"):
            f(); print("ok", n)
    if "--scene" in sys.argv:
        scene_checks(Path(sys.argv[sys.argv.index("--scene") + 1]))
