# Validation log: NACA 0012 vs NASA TMR

Case: NASA Turbulence Modeling Resource 2D NACA 0012 validation, SA model, M = 0.15,
Re = 6 million per chord, T = 300 K, α = 0°, 10°, 15°. Solver: SU2 8.6.0 (OpenMP build),
config based on SU2's `TestCases/rans/naca0012/turb_NACA0012_sa.cfg`, started from freestream.
Reference: CFL3D SA results on TMR's 897×257 grid (`examples/naca0012_tmr/reference/`).
Runs: Linux VM, 4 cores.

## Result (current criteria)

Both grids converged iteratively (4000 iterations; every case passes the drag-drift check).
CFL3D 897×257 SA values in brackets.

| α | CL, 449×129 | CD, 225×65 | CD, 449×129 | CD, extrapolated | Verdict |
|---|---|---|---|---|---|
| 0° | −3.0e−6 [≈0] | 0.00903 (+10.2%) | 0.00833 (+1.8%) | 0.00810 (−1.1%) [0.00819] | pass |
| 10° | 1.0960 (+0.5%) [1.0909] | 0.01838 (+49.3%) | 0.01361 (+10.6%) | 0.01202 (−2.4%) [0.01231] | pass |
| 15° | 1.5459 (−0.02%) [1.5461] | 0.03850 (+81.3%) | 0.02463 (+16.0%) | 0.02001 (−5.8%) [0.02124] | **lift pass, drag fails** |

- **Lift** passes everywhere, within 0.5% on the 449×129 grid.
- **Drag** (Richardson extrapolation, second order assumed) is within 5% of CFL3D at 0° and 10°.
  At 15° it overshoots to −5.8%. The error falls about 5.1x per grid doubling at 15° (vs about 4.7x at 10°).
  The 225×65 grid is too coarse at high angle for a clean second-order extrapolation.
  The 897×257 grid is needed to settle 15°. That check is marked `xfail(strict=True)` in the test suite,
  so it shows up as a known gap and turns into an error if it ever starts passing unnoticed.
- The 449×129 results reproduced to every printed digit across two separate runs (same inputs, same solver binary).

## What happened along the way (kept on purpose)

1. **First attempt: the residual stopping rule was wrong.** The first case setup stopped when the density
   residual reached 1e-9. At α = 0° that happened at iteration 147, while drag was still 21% above its
   converged value. Drag then came out +23% (0°) and +18% (15°) vs CFL3D, and the test failed.
   That was a case-setup bug, not grid error. Fix: a deep residual target (1e-12, normally not reached, so runs
   end at ITER), plus a new simplan feature, the `at: drift` output with a check, which fails any case whose drag
   still moves more than 0.5% over the last 500 iterations.
   Re-checked 2026-12-19: with the 4 OpenMP threads the example uses, the residual crosses 1e-9 at
   iteration 147 with CD = 0.01009 (+21% vs. the converged 0.008334). With 2 threads the solver takes a
   slightly different path (floating-point sums in a different order) and crosses at iteration 150 with
   drag +16%. The exact numbers depend on the thread count; the conclusion does not.

2. **Iterative convergence study (449×129, 4000 iterations, residual target 1e-12):**

   | α | iterations | final log10 rms(ρ) | CL | CD | CD vs CFL3D |
   |---|---|---|---|---|---|
   | 0° | 4000 | −9.24 (stalls) | −3.0e−6 | 0.008334 | +1.8% |
   | 10° | 4000 | −11.69 | 1.09603 | 0.013610 | +10.6% |
   | 15° | 4000 | −11.47 | 1.54586 | 0.024634 | +16.0% |

   CL is within 0.5% of CFL3D at all angles. At 10°, drag error falls from +50% on 225×65 to +10.6% on
   449×129, a factor of about 4.7 per grid doubling. That is consistent with second-order grid convergence,
   so the remaining drag error is discretization error.

3. **First drag tolerance replaced, and the replacement also misses at 15°.** The first drag tolerance (CD within 15% of CFL3D on 449×129 alone) was set
   after seeing only the 10° result. With converged runs it failed at 15° (+16.0%). Rather than widen it after
   the fact, the drag criterion became a grid-convergence check: run 225×65 and 449×129, Richardson-extrapolate
   assuming second order, and require the extrapolated CD within 5% of CFL3D. The seven TMR codes themselves
   spread 2–4% in CD on 897×257. This criterion was also chosen after seeing data, and it still fails at 15°
   (−5.8%). No third criterion was invented; the 15° drag check stays a documented expected failure.

## Not yet validated

- The 897×257 grid itself (too slow for a 4-core VM: about 4x the 449×129 cost per case).
- Any other machine, cluster, or Windows.
