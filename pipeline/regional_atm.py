"""Regional-atmosphere correction for the THEMIS pipeline (default since 2026-11-19).

Rogers' `themis_correct` derives one atmospheric transmittance per TES footprint i,
    atm_trans_i = mean(E over the footprint) / TES surface emissivity of footprint i,
and divides each pixel by the transmittances of the footprints that cover it. Pixels outside
footprints get no value, and each footprint's TES noise appears as a footprint-sized patch.

Here the same per-footprint transmittances (`atm` = -ln atm_trans in <id>_tes.hdf) are combined
over a latitude window instead: for every image row, T(row) = exp(-median atm_i) over the
footprints whose centroid lies within +-window/2 degrees of the row's latitude (at least
`min_footprints`), per band. Footprints whose atm is not finite are left out: themis_correct gives
atm = +inf (transmittance 0) to footprints with no valid THEMIS pixel, e.g. footprints outside a
cropped lev2, and NaN in the RDR chain; they carry no atmosphere estimate. Then surf = E / T(row) for every pixel with valid E, where E is the
THEMIS emissivity from themis_emissivity_full.dv (identical to the E inside themis_correct).

Window: 1 deg since 2026-12-02 (3 deg from 2026-11-19). The 1 deg window is the choice of the decision
rule frozen in massif-themis-analysis/wiki/methods/atm-correction-validation-plan.md: lowest
leave-orbit-out error of the atmosphere estimate against independent TES orbits (P2, 173 scenes,
101,212 footprints; eligible 0.5, 1 and 5 deg; 3 deg narrowly ineligible). Earlier justification
(cross-scene repeatability, sweep 0.5-8 deg): themis-pipeline-validation.md §4.2.

Height term (optional, `height_scale_km`; added 2026-12-02). A row-wide T over-corrects pixels that sit
above the window's footprints and under-corrects pixels below them, because the atmospheric column
shrinks with height (massif-themis-analysis/wiki/methods/atm-correction-validation-plan.md, "Production at
1°, and the elevation test redone": residual dust loading -0.051 per km of height above the window).
With height_scale_km = H, every footprint's atm is first referred to the row's reference elevation z_ref
(median elevation of the window's footprints), atm_i * exp((z_i - z_ref)/H), the median of those is
A_ref(row), and each pixel gets its own optical depth
    atm(pixel) = A_ref(row) * exp(-(z_pixel - z_ref)/H),   surf = E * exp(atm(pixel)).
Elevations come from the ISIS MOLA radius cube (DN = radius - 3,396,000 m, 463 m/pixel), bilinear;
footprint elevations are means over the footprint polygon. With height_scale_km = None the result is
identical to the row-only correction.

Row latitudes come from the lev2 cube or, once it is cleaned up, from the <id>.georef.json sidecar
(same grid), so `apply(..., redo=True)` works on finished scenes.

Datasets written into <id>_tes.hdf (davinci layout: band, line, sample):
  surf            regional-atmosphere surface emissivity (replaces themis_correct's)
  surf_footprint  themis_correct's per-footprint surface emissivity (the original `surf`)
  emiss           E, THEMIS emissivity before atmospheric correction (0 = invalid)
  t_regional      T(row), 9 x lines (with the height term: T at the row's reference elevation z_ref)
  z_ref           (height term only) reference elevation per row, m (MOLA DN units)
  elev            (height term only) pixel elevation, lines x samples, int16 m (MOLA DN units)
  attrs on root:  atm_mode, atm_window_deg, atm_min_footprints, atm_n_footprints, atm_height_scale_km
                  (0 = no height term), atm_dem
"""
from __future__ import annotations

import os
from pathlib import Path

import h5py
import numpy as np

MARS_LL = "+proj=longlat +R=3396190 +no_defs"
DEFAULT_DEM = Path(os.environ.get("ISISDATA", Path.home() / "Documents/Research/ISIS_DATA")) \
    / "base" / "dems" / "molaMarsPlanetaryRadius0004.cub"


def footprint_polygons(tesover_hdf: Path) -> list:
    from shapely import wkt as shp_wkt
    with h5py.File(tesover_hdf, "r") as f:
        polys = [p for p in f["wkt"][()][0].decode().split("\n") if p.strip()]
    return [shp_wkt.loads(p) for p in polys]


def footprint_lats(tesover_hdf: Path) -> np.ndarray:
    return np.array([p.centroid.y for p in footprint_polygons(tesover_hdf)])


def grid_info(lev2: Path) -> tuple:
    """(height, width, affine transform, crs) of a lev2 cube or a georef.json sidecar."""
    if Path(lev2).suffix == ".json":
        import json
        from affine import Affine
        g = json.loads(Path(lev2).read_text())
        return g["height"], g["width"], Affine(*g["transform"]), g["crs_wkt"]
    import rasterio
    with rasterio.open(str(lev2)) as src:
        return src.height, src.width, src.transform, src.crs


def row_latitudes(lev2: Path) -> np.ndarray:
    """Latitude of each image row at the strip's center column, from a lev2 cube or a georef.json."""
    from pyproj import Transformer
    h, w, tr, crs = grid_info(lev2)
    to_ll = Transformer.from_crs(crs, MARS_LL, always_xy=True).transform
    _, lat = to_ll(np.full(h, tr.c + tr.a * w / 2), tr.f + tr.e * (np.arange(h) + 0.5))
    return np.asarray(lat)


class Dem:
    """Bilinear samples of the ISIS MOLA radius cube (int16 DN = radius - 3,396,000 m; nodata -> NaN).
    Coordinates go through the cube's own CRS (SimpleCylindrical, central meridian 180)."""

    def __init__(self, path: Path | None = None):
        import rasterio
        self.path = Path(path or DEFAULT_DEM)
        self.src = rasterio.open(self.path)
        self.crs = self.src.crs

    def _frac(self, x, y):
        c, r = ~self.src.transform * (np.asarray(x, float), np.asarray(y, float))
        return np.asarray(r) - 0.5, np.asarray(c) - 0.5          # pixel-center coordinates

    def _window(self, r, c, pad=3):
        from rasterio.windows import Window
        r0 = int(max(np.floor(np.nanmin(r)) - pad, 0)); c0 = int(max(np.floor(np.nanmin(c)) - pad, 0))
        r1 = int(min(np.ceil(np.nanmax(r)) + pad + 1, self.src.height))
        c1 = int(min(np.ceil(np.nanmax(c)) + pad + 1, self.src.width))
        z = self.src.read(1, window=Window(c0, r0, c1 - c0, r1 - r0)).astype(np.float32)
        z[z == self.src.nodata] = np.nan
        return z, r0, c0

    def sample_xy(self, x, y) -> np.ndarray:
        """Elevation (m, DN units) at DEM-CRS coordinates, bilinear."""
        from scipy.ndimage import map_coordinates
        r, c = self._frac(x, y)
        z, r0, c0 = self._window(r, c)
        return map_coordinates(z, [r - r0, c - c0], order=1, mode="nearest").reshape(np.shape(r))

    def sample_ll(self, lon, lat) -> np.ndarray:
        """Elevation at planetocentric lon/lat (deg, +E, 0-360 or -180-180)."""
        from pyproj import Transformer
        if not hasattr(self, "_ll"):
            self._ll = Transformer.from_crs(MARS_LL, self.crs, always_xy=True).transform
        lon = (np.asarray(lon, float) + 180) % 360 - 180
        x, y = self._ll(lon, np.asarray(lat, float))
        return self.sample_xy(x, y)

    def image(self, lev2: Path, step: int = 8, chunk: int = 2048) -> np.ndarray:
        """Elevation (m) of every pixel of an image grid (lines, samples), float32. DEM coordinates are
        computed exactly every `step` pixels and interpolated linearly in between (the map projection is
        smooth over `step` pixels), then the DEM is sampled bilinearly at every pixel."""
        from pyproj import Transformer
        from scipy.interpolate import RegularGridInterpolator
        from scipy.ndimage import map_coordinates
        h, w, tr, crs = grid_info(lev2)
        rr = np.unique(np.r_[np.arange(0, h, step), h - 1]); cc = np.unique(np.r_[np.arange(0, w, step), w - 1])
        C, R = np.meshgrid(cc + 0.5, rr + 0.5)
        x, y = tr * (C, R)
        X, Y = Transformer.from_crs(crs, self.crs, always_xy=True).transform(x, y)
        dr, dc = self._frac(X, Y)
        z, r0, c0 = self._window(dr, dc)
        fr = RegularGridInterpolator((rr, cc), dr - r0); fc = RegularGridInterpolator((rr, cc), dc - c0)
        out = np.empty((h, w), np.float32)
        cols = np.arange(w)
        for a in range(0, h, chunk):
            b = min(a + chunk, h)
            P = np.stack(np.meshgrid(np.arange(a, b), cols, indexing="ij"), -1).reshape(-1, 2).astype(float)
            out[a:b] = map_coordinates(z, [fr(P), fc(P)], order=1, mode="nearest").reshape(b - a, w)
        return out

    def footprint_means(self, polys: list, spacing_deg: float = 0.005) -> np.ndarray:
        """Mean elevation (m) inside each footprint polygon (lon/lat), sampled every `spacing_deg`;
        the centroid when the polygon is smaller than the spacing."""
        import shapely
        lon, lat, idx = [], [], []
        for i, p in enumerate(polys):
            x0, y0, x1, y1 = p.bounds
            gx, gy = np.meshgrid(np.arange(x0 + spacing_deg / 2, x1, spacing_deg),
                                 np.arange(y0 + spacing_deg / 2, y1, spacing_deg))
            gx, gy = gx.ravel(), gy.ravel()
            ins = shapely.contains_xy(p, gx, gy) if len(gx) else np.zeros(0, bool)
            if not ins.any():
                c = p.centroid; gx, gy, ins = np.array([c.x]), np.array([c.y]), np.array([True])
            lon.append(gx[ins]); lat.append(gy[ins]); idx.append(np.full(int(ins.sum()), i))
        if not polys:
            return np.zeros(0)
        z = self.sample_ll(np.concatenate(lon), np.concatenate(lat))
        idx = np.concatenate(idx)
        s = np.bincount(idx, np.nan_to_num(z), len(polys)); n = np.bincount(idx, np.isfinite(z), len(polys))
        with np.errstate(invalid="ignore", divide="ignore"):
            return np.where(n > 0, s / n, np.nan)


def present_bands(atm: np.ndarray) -> np.ndarray:
    """Bands with a finite atmosphere in at least one footprint. All 9 for a 10-band observation; for a
    partial-band one (pad_to_ten_bands: missing filters NULL, e.g. 8-band scenes lack filters 1-2) the
    missing bands are NaN in every footprint and must not veto the others."""
    return np.isfinite(atm).any(axis=0)


def regional_transmittance(atm: np.ndarray, fp_lat: np.ndarray, row_lat: np.ndarray,
                           window_deg: float, min_footprints: int) -> np.ndarray:
    """atm: (N, 9) -ln transmittance per footprint. Returns T (9, lines); NaN where too few footprints
    and in bands the observation lacks."""
    T = np.full((atm.shape[1], len(row_lat)), np.nan, np.float32)
    b = present_bands(atm)
    keep = np.all(np.isfinite(atm[:, b]), axis=1)  # footprints with no THEMIS pixels: atm = inf/NaN
    atm, fp_lat = atm[keep], fp_lat[keep]
    rl = np.round(row_lat, 2)
    for lat0 in np.unique(rl):
        near = np.abs(fp_lat - lat0) <= window_deg / 2
        if near.sum() >= min_footprints:
            T[:, rl == lat0] = np.exp(-np.nanmedian(atm[near], axis=0))[:, None]
    return T


def regional_atm_height(atm: np.ndarray, fp_lat: np.ndarray, fp_z: np.ndarray, row_lat: np.ndarray,
                        window_deg: float, min_footprints: int, height_scale_km: float):
    """Height-referred regional atmosphere. fp_z in m. Returns A_ref (9, lines), the median over the window
    of atm_i * exp((z_i - z_ref)/H), and z_ref (lines), the median footprint elevation of the window (m).
    NaN where too few footprints (with finite atm and elevation) and in bands the observation lacks."""
    A = np.full((atm.shape[1], len(row_lat)), np.nan, np.float64)
    zr = np.full(len(row_lat), np.nan)
    b = present_bands(atm)
    keep = np.all(np.isfinite(atm[:, b]), axis=1) & np.isfinite(fp_z)
    atm, fp_lat, fp_z = atm[keep], fp_lat[keep], fp_z[keep]
    Hm = 1000.0 * height_scale_km
    rl = np.round(row_lat, 2)
    for lat0 in np.unique(rl):
        near = np.abs(fp_lat - lat0) <= window_deg / 2
        if near.sum() >= min_footprints:
            z0 = float(np.median(fp_z[near]))
            sel = rl == lat0
            with np.errstate(all="ignore"):              # absent bands are all-NaN
                A[:, sel] = np.nanmedian(atm[near] * np.exp((fp_z[near] - z0) / Hm)[:, None], axis=0)[:, None]
            zr[sel] = z0
    return A, zr


def apply(tes_hdf: Path, emiss_hdf: Path, tesover_hdf: Path, lev2: Path,
          window_deg: float = 1.0, min_footprints: int = 5, redo: bool = False,
          height_scale_km: float | None = None, dem: Path | None = None) -> dict:
    """redo: recompute the regional `surf` of an already-converted _tes.hdf from its stored
    `surf_footprint` and `emiss` (emiss_hdf is then not needed). height_scale_km: see the module
    docstring (None or 0 = row-only correction)."""
    H = float(height_scale_km) if height_scale_km else 0.0
    with h5py.File(tes_hdf, "r") as f:
        done = "surf_footprint" in f
        if done and not redo:
            return {"skipped": "exists", "atm_window_deg": float(f.attrs.get("atm_window_deg", np.nan))}
        surf_fp = f["surf_footprint" if done else "surf"][()].astype(np.float32)
        atm = f["atm"][()][:, 0, :].T.astype(np.float64)          # (N, 9)
        E = f["emiss"][()].astype(np.float32) if done else None
    if E is None:
        with h5py.File(emiss_hdf, "r") as f:
            E = f["emiss"][()].astype(np.float32)
    if E.shape != surf_fp.shape:
        raise ValueError(f"emiss {E.shape} vs surf {surf_fp.shape}")
    polys = footprint_polygons(tesover_hdf)
    fp_lat = np.array([p.centroid.y for p in polys])
    if len(fp_lat) != len(atm):
        raise ValueError(f"{len(fp_lat)} footprints in tesover vs {len(atm)} atm rows")
    row_lat = row_latitudes(lev2)
    if len(row_lat) != E.shape[1]:
        raise ValueError(f"lev2 has {len(row_lat)} lines, surf {E.shape[1]}")
    b = present_bands(atm)
    E[~np.isfinite(E)] = 0
    extra, hres = {}, {}
    if H > 0:
        D = Dem(dem)
        fp_z = D.footprint_means(polys)
        z = D.image(lev2)
        if z.shape != E.shape[1:]:
            raise ValueError(f"elevation grid {z.shape} vs surf {E.shape[1:]}")
        A, zr = regional_atm_height(atm, fp_lat, fp_z, row_lat, window_deg, min_footprints, H)
        T = np.exp(-A).astype(np.float32)
        rowok = np.all(np.isfinite(A[b]), axis=0) & np.isfinite(zr)
        valid = (E[8] > 0) & rowok[:, None] & np.isfinite(z)
        dz = z - zr[:, None].astype(np.float32)                       # m
        with np.errstate(invalid="ignore", over="ignore"):
            f_h = np.exp(-dz / (1000.0 * H))                          # (lines, samples)
            surf = np.where(valid[None], E * np.exp(A[:, :, None].astype(np.float32) * f_h[None]), 0)
        surf = surf.astype(np.float32)
        extra = dict(z_ref=zr.astype(np.float32),
                     elev=np.where(np.isfinite(z), np.round(z), -32768).astype(np.int16))
        dzv = dz[valid]
        hres = dict(atm_dem=str(D.path),
                    dz_valid_p10_m=float(np.percentile(dzv, 10)) if dzv.size else None,
                    dz_valid_p90_m=float(np.percentile(dzv, 90)) if dzv.size else None,
                    n_footprints_with_elev=int(np.isfinite(fp_z).sum()))
    else:
        T = regional_transmittance(atm, fp_lat, row_lat, window_deg, min_footprints)
        rowok = np.all(np.isfinite(T[b]) & (T[b] > 0), axis=0)
        valid = (E[8] > 0) & rowok[:, None]
        with np.errstate(invalid="ignore", divide="ignore"):
            surf = np.where(valid[None], E / T[:, :, None], 0).astype(np.float32)
    surf[~b] = 0                                   # bands the observation lacks: 0 = invalid
    comp = dict(compression="gzip", compression_opts=4, shuffle=True,
                chunks=(1, min(512, E.shape[1]), E.shape[2]))
    # write a complete new file, then replace: a crash never leaves a half-modified _tes.hdf
    tmp = tes_hdf.with_name(tes_hdf.name + ".partial")
    with h5py.File(tes_hdf, "r") as src, h5py.File(tmp, "w") as f:
        for k in src:
            if k not in ("surf", "surf_footprint", "emiss", "t_regional", "z_ref", "elev"):
                src.copy(src[k], f, name=k)
        f.create_dataset("surf", data=surf, **comp)
        f.create_dataset("surf_footprint", data=surf_fp, **comp)
        f.create_dataset("emiss", data=E, **comp)
        f.create_dataset("t_regional", data=T)
        if extra:
            f.create_dataset("z_ref", data=extra["z_ref"])
            f.create_dataset("elev", data=extra["elev"], compression="gzip", compression_opts=4, shuffle=True,
                             chunks=(min(512, E.shape[1]), E.shape[2]))
        f.attrs.update(atm_mode="regional", atm_window_deg=window_deg,
                       atm_min_footprints=min_footprints, atm_n_footprints=len(atm),
                       atm_n_footprints_used=int(np.all(np.isfinite(atm[:, b]), axis=1).sum()),
                       atm_bands_present=np.flatnonzero(b) + 1, atm_height_scale_km=H,
                       atm_dem=hres.get("atm_dem", ""))
    tmp.replace(tes_hdf)
    return dict(atm_window_deg=window_deg, n_footprints=len(atm), bands_present=(np.flatnonzero(b) + 1).tolist(),
                n_footprints_used=int(np.all(np.isfinite(atm[:, b]), axis=1).sum()), rows_with_T=int(rowok.sum()),
                rows_total=len(row_lat), valid_px_regional=int(valid.sum()),
                valid_px_footprint=int((surf_fp[8] > 0).sum()), atm_height_scale_km=H, **hres)
