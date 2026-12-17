# Post-process before crop: implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** `thm_post_process.dv` (rectify → deplaid → `arc()` → destreak) runs on the full projected strip of every scene, and its result is cropped to the production grid by pixel offset, so the constant-radiance removal actually happens before `themis_correct`.

**Architecture:** `step_crop` keeps a copy of the uncropped lev2 (`<id>.lev2full.cub`). `step_canonical` post-processes that copy, then crops the result with ISIS `crop` at the pixel offset between the two labels' upper-left corners. Gates turn a failed post-process or a grid mismatch into a scene status. A warning-only QA records the additive-radiance intercept.

**Tech Stack:** Python 3 (`pipeline/themis_pipeline.py`), ISIS 9 (`crop`, `cam2map`, `maptrim`), Davinci (`thm_post_process.dv`), numpy, pvl.

**Spec:** `docs/superpowers/specs/2026-12-10-post-process-before-crop-design.md` (approved by Michael 2026-12-11).

## Global Constraints

- No change to `themis_correct`, the regional window (1°), the height term (33.3 km), the band set or the radiometry (no scale factor).
- `PIPELINE_VERSION = "2.2.0"`.
- Crop by pixel offset (ISIS `crop`), never a second `maptrim` on the davinci-written cube.
- Failure strings: "Cannot rectify", "Cannot find the corners", "not a struct" → status `post_process_failed`.
- Grid gate: same rows and columns, upper-left corner within 0.1 pixel.
- Intercept QA: row blocks of 200 lines, Tmax SD ≥ 3 K, target < 0.01 in bands 4–8, warning only.
- Templated scenes (`--map-template`, no crop) post-process the lev2 directly, as the spec says for scenes without a crop.
- Validation runs write to a new local work directory (`~/themis_work_v22`); production `~/themis_work_prod` is not touched.

## Review Focus

1. **A rerun of a finished 2.1.1 scene:** the scene has a `.lev2.cropped` marker but no lev2 (cleanup deleted it). Today `step_crop` returns early when the marker matches, leaving a fresh full-strip lev2 uncropped. Expected: the crop is redone. Test in Task 1.
2. **A crash between crop and canonical:** the lev2 is cropped but `lev2full` is missing. Expected: `lev2full` is re-projected from lev1, not silently replaced by the cropped lev2. Test in Task 2.
3. **Corner offsets that are not whole pixels** (labels from different grids). Expected: `grid_mismatch`, never a rounded crop. Test in Task 1.
4. **A post-process that writes an output equal to its input** with no error string. Expected: `post_process_failed`. Test in Task 2.
5. **Partial-band scenes:** ISIS `crop` must keep all bands so `pad_to_ten_bands` still sees the filters. Checked in Task 2 by the band count of the cropped output.

---

### Task 1: Pixel-offset helpers and the crop-marker fix

**Files:**
- Modify: `pipeline/themis_pipeline.py` (`step_crop`; new helpers after it)
- Test: `pipeline/test_post_process.py` (new; plain-assert script like `test_tes_hdf_check.py`)

**Interfaces:**
- Produces: `map_corner(path: Path) -> tuple[float, float, float, int, int]` (ulx m, uly m, resolution m/px, samples, lines); `pixel_offset(full: Path, sub: Path, tol: float = 0.1) -> tuple[int, int]` (0-based sample, line; raises `PipelineError("grid_mismatch", ...)` if a fractional part exceeds `tol`, the resolutions differ by more than 1e-6 relative, or the subgrid runs outside the full grid); `Paths.lev2full` → `<id>.lev2full.cub`.

- [ ] **Step 1: Write the failing tests** — `test_pixel_offset_whole`, `test_pixel_offset_fractional_raises`, `test_pixel_offset_outside_raises`, `test_crop_marker_ignored_for_fresh_lev2`. The first three write minimal ISIS-style labels (pvl text with `Core/Dimensions` and `Mapping`) to a temp dir: full ul (−29974.436670557, −1639806.7227427), res 97.636601532759, 623 × 1887; sub ul shifted by (+82, −0) pixels → `(82, 0)`; a shift of 82.4 px → `grid_mismatch`; a sub of 700 samples → `grid_mismatch`. The fourth monkeypatches `run` to record calls, writes a label with `MinimumLatitude` plus a matching marker, and asserts `maptrim` was called.
- [ ] **Step 2: Run** `python pipeline/test_post_process.py` → fails (functions missing; marker test sees no maptrim call).
- [ ] **Step 3: Implement** the two helpers and `Paths.lev2full`. In `step_crop`, honor the marker only when the lev2 label has no `MinimumLatitude` (a cropped cube); before `maptrim`, copy the lev2 to `lev2full`.
- [ ] **Step 4: Run** the tests → pass.

### Task 2: Post-process the full strip, crop, gates

**Files:**
- Modify: `pipeline/themis_pipeline.py` (`step_canonical`, `cleanup`, `PIPELINE_VERSION`)
- Test: `pipeline/test_post_process.py`

**Interfaces:**
- Consumes: `pixel_offset`, `Paths.lev2full`.
- Produces: `post_process_errors(log_text: str) -> list[str]`; `removed_fraction(lev2: Path, canon: Path) -> dict[int, float]` (filter → median(lev2 − canon) / median(lev2) on pixels valid in both); `step_canonical(p, env, mode, cropped: bool) -> dict` with keys `source` ("lev2full" or "lev2"), `offset`, `removed_fraction`.

- [ ] **Step 1: Write the failing tests** — `test_gate_strings` (each of the three strings found; clean text → `[]`); `test_identical_output_fails` (monkeypatched davinci that copies its input → `PipelineError` status `post_process_failed`); `test_version` (`PIPELINE_VERSION == "2.2.0"`); `test_lev2full_reprojected_when_missing` (cropped, no lev2full → `cam2map` called with `to=` lev2full).
- [ ] **Step 2: Run** → fail.
- [ ] **Step 3: Implement.** Runbook mode: source = `lev2full` if a crop was applied, else lev2; if a crop was applied and `lev2full` is missing, `cam2map` lev1 → `lev2full`. Run davinci to `<id>.ppfull.cub` (check=False), apply `post_process_errors`, then `crop from=ppfull to=<id>.cub+BandSequential sample=s+1 line=l+1 nsamples nlines` (dimensions of the cropped lev2), grid gate (`pixel_offset(p.lev2, p.canonical)` must be (0, 0)), identical-output gate on filters 3–9, record `removed_fraction`. Delete `ppfull` and `lev2full` on success. `cleanup` also removes `lev2full` and `ppfull`. RDR mode unchanged.
- [ ] **Step 4: Run** → pass; also `python pipeline/test_tes_hdf_check.py` and `python pipeline/test_regional_atm.py` still pass.
- [ ] **Step 5: Real-cube check** on `~/themis_rebuild/postfirst_I42367003`: the offset crop of `pp_full.cub` equals `ppfirst_crop.cub` in filters 3, 5, 9 and keeps 10 bands.

### Task 3: Intercept QA

**Files:**
- Modify: `pipeline/themis_pipeline.py` (new `additive_intercept`; called from `process` after `pad_bands`)
- Test: `pipeline/test_post_process.py`

**Interfaces:**
- Produces: `additive_intercept(cube: Path, block: int = 200, min_sd_K: float = 3.0) -> dict` with `n_blocks` and `ratio` {filter: median over blocks of intercept / median B}; recorded as manifest step `intercept_qa` for both lev2 and canonical; warning string added to the QA warnings when any of filters 4–8 has ratio ≥ 0.01.

- [ ] **Step 1: Failing test** `test_intercept_recovers_additive`: synthetic 3-block cube with Tmax spread 260–300 K, L = 0.95 B(T) + 0.05 median B in filter 5 → ratio[5] within 0.005 of 0.05; filter 9 without offset → |ratio| < 0.005.
- [ ] **Step 2–4:** run (fail), implement (Tmax = max brightness temperature over filters 3–9 per pixel; least squares L = a B(Tmax) + c per block and filter; radiance ×1e4 to W m⁻²), run (pass).

### Task 4: Validation on 8 scenes

- [ ] Run `scripts/run_pipeline_batch.py --ingest runbook --work-dir ~/themis_work_v22 --max-parallel 3 --scenes I43041002 I42367003 I09664004 I50710003 I40183004 I15488004 I34359002 I42508002` (two Hellas: I40183004, I15488004; two templated: I34359002, I42508002). About 3.5 h, set by I09664004.
- [ ] Pass criteria (spec): no gate failure; grid equals production (`georef.json` transform and shape); intercept < 0.01 in bands 4–8 (or reported); inverted share below production. If I42367003's deplaid residual recurs, report before the batch; do not change the step order.
- [ ] Record in `massif-themis-analysis/wiki/results/v2-cold-pixel-overcorrection.md` and `log.md`. Commit only when Michael asks.
