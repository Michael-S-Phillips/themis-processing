# Post-process the full strip before cropping (design, 2026-12-10)

Status: proposed, awaiting Michael's approval. Evidence: `massif-themis-analysis/wiki/results/v2-cold-pixel-overcorrection.md`.

## Why

`step_canonical` runs `thm_post_process.dv` (rectify → deplaid → `arc()` → destreak → reconstitute) on the **cropped**
lev2. `thm.rectify` needs the strip's own edges and corners and fails on cropped cubes ("Total y_shear angle is zero" or
"Cannot find the corners of the image"). Every later step then fails silently and `<id>.cub` is the lev2 unchanged
(4 of 4 rebuilt scenes; the step took a median 1.3 s in all 300 production scenes, 299 of them cropped or templated).
So the constant-radiance removal (`arc()`) never ran. The additive, dust-shaped radiance it should remove
(5–10 % of the surface signal at 8.56–11.04 µm) stays in, and the multiplicative TES/regional correction over-corrects
pixels colder than their rows: 6–76 % inverted spectra at 2.5 to >20 K below the row median (163 scenes).

Prototype on I43041002 (rectify with `trust=1`, then the unchanged `themis_correct` and regional atmosphere):
inverted pixels 4.8 % → 1.2 %; the 9.35 − 12.57 µm emissivity no longer depends on pixel temperature
(−0.018 to −0.022 in every bin, production +0.035 to −0.030); scene band medians change by ≤ 0.0005.

## Goals / non-goals

- Goal: `thm_post_process.dv` runs as written (deplaid, `arc()`, destreak) on every scene, before `themis_correct`.
- Goal: a failed post-process stops the scene with a status, never passes silently.
- Non-goals: no change to `themis_correct`, the regional window (1°), the height term (33.3 km), the band set, or the
  radiometry (no scale factor). No new correction method of our own.

## Approaches

- **A. Post-process the full projected strip, then crop by pixel offset (recommended).** rectify gets the strip's
  edges. Tested on I42367003: no rectify error, same grid as production (1151 × 541), same valid pixels.
- B. Keep crop-first and call rectify with `trust=1`. Works for the "y_shear" failure (I43041002, I50710003) but not
  for "Cannot find the corners" (I42367003, I09664004). Rejected.
- C. Remove the additive term ourselves (per-row-block intercept of radiance against B(Tmax)). Departs from the
  published, team-used method and would need its own validation. Rejected; kept only as a QA check (below).

## Changes (`pipeline/themis_pipeline.py`)

1. Step order: ingest → spiceinit → cam2map → keep the uncropped lev2 as `<id>.lev2full.cub` → crop lev2 (as now) →
   canonical: `thm_post_process.dv` on `lev2full` → crop the result to the cropped lev2's grid **by pixel offset**
   (ISIS `crop` sample/line/nsamples/nlines from the two labels' upper-left corners and resolution), not by a second
   `maptrim`: the davinci-written label keeps ~6 significant figures and `maptrim` gave one extra row in I09664004.
   Delete `lev2full` after the canonical step. Scenes without a crop post-process the lev2 directly.
2. Post-process gate: fail as `post_process_failed` if the davinci output contains "Cannot rectify",
   "Cannot find the corners" or "not a struct", or if `<id>.cub` equals the lev2 in bands 3–9. Record in the manifest the
   median radiance removed per band (lev2 − canonical, as a fraction).
3. Grid gate: cropped canonical and cropped lev2 must have the same rows/columns and transforms within 0.1 pixel.
4. QA (recorded, warning only): the additive-radiance intercept (row blocks of 200 lines with Tmax SD ≥ 3 K; radiance
   against B(Tmax) per band; intercept / median B). Target < 0.01 in bands 4–8. Production I43041002: 0.05–0.08;
   prototype: < 0.007.
5. `PIPELINE_VERSION = "2.2.0"`. The batch reruns every scene not `ok` at the current version.

## Validation before the batch

Run 8 scenes with the new code: I43041002, I42367003, I09664004, I50710003, two Hellas scenes, two of the 12 templated
(`map_template`) scenes. Pass: no gate failure; grid equals production; intercept < 0.01 in bands 4–8 (or reported);
inverted share below production. I42367003 is the open case: there, deplaid before `arc()` left 0.01–0.04 of the
intercept (only one row block measurable). If that pattern recurs in the validation set, bring it back before the batch;
do not change the runbook's step order on our own.

## Cost and downstream

- `themis_correct` must rerun on the corrected radiance: 280 h serial over 257 timed scenes (median 22 min, p90 3.4 h),
  about 4 days at 3 workers, with ASU's TES service up throughout.
- Then rebuild the pixel-temperature cache (`rebuild_pixel_tmax.py` reads the canonical cube), subset and night-subset
  spectra, the final run (new run name), the LPSC numbers and figures. The abstract's numbers will change.

## Left to the builder

Names of the new intermediates, where the gate strings are matched, and the test file (`pipeline/test_post_process.py`:
gate on a synthetic failed log, pixel-offset crop on a small cube, version check).
