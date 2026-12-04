#!/usr/bin/env python3
"""Plain-assert tests for themis_pipeline.tes_hdf_ok, the atm_correct output check (2026-12-03).

    python pipeline/test_tes_hdf_check.py                      # synthetic files
    python pipeline/test_tes_hdf_check.py --work ~/themis_work_prod   # also every scene there

With --work: every scene whose manifest says status ok must pass, and the six small scenes that failed
atm_empty under the old 0.5 MB size test must pass if present.
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path

import h5py
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import themis_pipeline as tp  # noqa: E402

SMALL_FALSE_FAILURES = ["I49645005", "I49324007", "I41123006", "I26258004", "I33906002", "I24864005"]


def _write(path: Path, surf=None, atm=None, compress=True):
    kw = dict(compression="gzip") if compress else {}
    with h5py.File(path, "w") as h:
        if surf is not None:
            h.create_dataset("surf", data=surf, **kw)
        if atm is not None:
            h.create_dataset("atm", data=atm)


def test_synthetic():
    rng = np.random.default_rng(0)
    surf = (0.95 + 0.01 * rng.standard_normal((9, 100, 80))).astype("f4")
    atm = (0.09 + 0.01 * rng.standard_normal((9, 1, 10))).astype("f4")
    with tempfile.TemporaryDirectory() as d:
        d = Path(d)
        f = d / "good.hdf"; _write(f, surf, atm)
        assert f.stat().st_size < 500_000, "the good synthetic file should be small, like the false failures"
        assert tp.tes_hdf_ok(f)
        assert not tp.tes_hdf_ok(d / "missing.hdf")
        (d / "empty.hdf").write_bytes(b"")
        assert not tp.tes_hdf_ok(d / "empty.hdf")
        (d / "junk.hdf").write_bytes(b"not an hdf file" * 100)
        assert not tp.tes_hdf_ok(d / "junk.hdf")
        f = d / "nosurf.hdf"; _write(f, None, atm); assert not tp.tes_hdf_ok(f)
        f = d / "noatm.hdf"; _write(f, surf, None); assert not tp.tes_hdf_ok(f)
        s = surf.copy(); s[8] = np.nan
        f = d / "nanb9.hdf"; _write(f, s, atm); assert not tp.tes_hdf_ok(f)
        s = surf.copy(); s[8] = 0.0
        f = d / "zerob9.hdf"; _write(f, s, atm); assert not tp.tes_hdf_ok(f)
        a = atm.copy(); a[0:2] = np.nan; s = surf.copy(); s[0:2] = np.nan
        f = d / "padded.hdf"; _write(f, s, a); assert tp.tes_hdf_ok(f), "padded 8-band scene: bands 1-2 null"
        a = atm.copy(); a[3, 0, :] = np.inf
        f = d / "badatm.hdf"; _write(f, surf, a); assert not tp.tes_hdf_ok(f), "no footprint finite in bands 3-9"
        a = atm.copy(); a[3, 0, :-1] = np.inf
        f = d / "oneatm.hdf"; _write(f, surf, a); assert tp.tes_hdf_ok(f), "one good footprint is enough here"
        f = d / "8band.hdf"; _write(f, surf[:8], atm[:8]); assert not tp.tes_hdf_ok(f)
    print("synthetic: ok")


def test_work(work: Path):
    n_ok = 0
    bad = []
    for m in sorted(work.glob("I*/I*.manifest.json")):
        try:
            st = json.loads(m.read_text()).get("status")
        except Exception:
            continue
        if st != "ok":
            continue
        n_ok += 1
        if not tp.tes_hdf_ok(m.parent / f"{m.parent.name}_tes.hdf"):
            bad.append(m.parent.name)
    assert not bad, f"scenes with status ok that fail the check: {bad}"
    seen = [s for s in SMALL_FALSE_FAILURES if (work / s / f"{s}_tes.hdf").exists()]
    fail = [s for s in seen if not tp.tes_hdf_ok(work / s / f"{s}_tes.hdf")]
    assert not fail, f"former false failures still rejected: {fail}"
    print(f"work: {n_ok} ok scenes pass; {len(seen)} former false failures pass")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--work", type=Path)
    a = ap.parse_args()
    test_synthetic()
    if a.work:
        test_work(a.work.expanduser())
    print("all tests passed")
