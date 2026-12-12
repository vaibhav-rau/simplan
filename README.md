# simplan

**Terraform-style plan/apply for simulation studies.** Declare a study in one YAML file
(template case, parameters, design of experiments, mesh, outputs). `simplan plan` shows
which cases are new, changed, failed or already done, and why, before you spend any compute.
`simplan apply` runs them in parallel, records every case in a versioned state file, writes one
results table, and picks up where it stopped after a crash.

v0 scope: **SU2 only, local machine only.** SLURM is next. OpenFOAM and an OpenMDAO bridge come after that.

```
$ simplan plan
Study: naca0012-aoa-sweep  (4 cases, design full_factorial)

  = done     69fc2654b4c1  aoa=0
  = done     6ed582c5a5d9  aoa=5
  ~ rerun    e763382999c5  aoa=10   (case.cfg changed)
  + create   0d1b0e7a9f21  aoa=20

Plan: 1 to create, 1 to rerun, 0 to retry, 0 to resume, 2 unchanged.
Estimate: ~20 s wall at concurrency 2 (median 9 s per case from 4 earlier runs; ~0.01 core-hours).
```

## 5-minute quickstart

You need Python 3.9+ and SU2 (tested with SU2 8.6.0).

1. **Install SU2.** Download the build for your OS from
   [su2code.github.io/download](https://su2code.github.io/download.html) (or the
   [GitHub releases](https://github.com/su2code/SU2/releases)), unzip it, and either add its
   `bin` folder to your PATH or point simplan at it:
   ```bash
   export SIMPLAN_SU2_CFD=/path/to/SU2/bin/SU2_CFD        # macOS / Linux
   setx SIMPLAN_SU2_CFD C:\path\to\SU2\bin\SU2_CFD.exe     # Windows (new terminal after)
   ```
2. **Install simplan** from this folder:
   ```bash
   pip install -e .            # add [parquet] for results.parquet as well as results.csv
   ```
3. **Create the example study** (NACA 0012, SA RANS, α = 0, 5, 10, 15°):
   ```bash
   simplan init naca && cd naca
   ```
4. **Plan, then apply:**
   ```bash
   simplan plan
   simplan apply          # asks to confirm; --yes to skip
   ```
   Each case runs 2000 SU2 iterations; the whole sweep takes a few minutes on 4 cores.
5. **Look at the results**:
   ```bash
   simplan show           # table; --format csv|json
   ```
   `results.csv` has one row per case: parameters, outputs, status, runtime.
6. **Change something and re-plan.** Edit `study.yaml` to `aoa: [0, 5, 10, 15, 20]`, or edit
   `case/case.cfg`, then run `simplan plan`. Only the affected cases are marked to run, and the plan says why.

> The example uses the coarse 225×65 grid so it's fast. Lift is within a few percent of NASA's reference,
> but drag on this grid is far too high. For drag, see [validation](#validation-naca-0012-vs-nasa-tmr).

## The study file

```yaml
name: naca0012-aoa-sweep
template: case                 # folder copied into every case
solver:
  kind: su2
  executable: SU2_CFD          # name on PATH, a path, or env SIMPLAN_SU2_CFD
  config: case.cfg             # rendered: {{ aoa }} -> value
  threads: 2                   # SU2_CFD -t 2 and OMP_NUM_THREADS
  timeout_minutes: 20
mesh:
  file: grids/n0012_225-65.su2 # simplan sets MESH_FILENAME for you; "grids/n0012_{{ grid }}.su2" works too
parameters:
  aoa: {range: [0, 15], step: 5}   # or a list [0, 5, 10], or {range: [lo, hi], num: N}
  mach: 0.15                       # a single value is fine too
design: full_factorial         # or {latin_hypercube: {samples: 20, seed: 0}}
outputs:
  - {name: CL, column: CL}                     # from SU2's history.csv; at: last (default) | max | min
  - {name: rms_rho, column: "rms[Rho]"}
  - {name: CD_drift, column: CD, at: drift, window: 500}         # relative change over last 500 iterations
  - {name: walltime, from: log, regex: "Wall time: ([0-9.]+)"}   # from solver.log
checks:
  - {output: CD_drift, max: 0.01}  # a case whose drag is still moving >1% is marked failed
backend:
  kind: local
  concurrency: 2               # cases at once (x threads each)
```

- **Placeholders.** `{{ name }}` anywhere in the SU2 config is replaced by that parameter's value.
  A placeholder with no matching parameter is an error. A parameter no file uses gets a warning.
  simplan also sets `MESH_FILENAME`, `TABULAR_FORMAT= CSV` and `CONV_FILENAME= history`, so outputs can be read.
- **Convergence checks.** A residual threshold alone can certify a case whose forces are still moving.
  In the NACA 0012 example, the density residual dipped below 1e-9 at iteration 147 while drag was still
  21% off its converged value. So outputs can be `at: drift` (relative change over the last `window`
  iterations), and `checks:` marks any case that misses a bound as failed. It is then retried on the next apply.
- **Mesh step.** Use `mesh: {file: ...}` for one mesh, with an optional placeholder in the path to pick a grid
  by parameter. For a generated mesh use
  `mesh: {command: "python make_mesh.py {{ chord }}", inputs: [make_mesh.py], output: mesh.su2,
  parameters: [chord]}`. Each distinct mesh is built once, under `.simplan/meshes/`, and shared by every case that uses it.
- **Latin hypercube.** Ranges are sampled continuously. Lists are sampled by stratified index. The same seed always gives the same points.
- **Custom tools.** `solver: {kind: command, run: "python my_solver.py {{ x }}", render: [input.txt]}`
  works for any program that writes a CSV history. It's experimental; SU2 is the supported path in v0.

## How it decides what to run

Every case gets a **fingerprint**: a SHA-256 over everything that can change its result.
That covers the rendered config, every other file in the template, the mesh contents (or mesh recipe),
the SU2 binary's own hash, and the parameter values.
The case ID is the fingerprint's first 12 characters, and the case runs in `runs/<case_id>/`.
Absolute paths are not part of it, so the same study gives the same IDs in any folder or on any machine.

| Plan symbol | Meaning |
|---|---|
| `+ create` | a parameter point never run before |
| `~ rerun`  | this point ran before with different inputs (the plan names what changed) |
| `! retry`  | the last attempt failed (solver error, timeout, missing output, or a failed check) |
| `> resume` | the last apply crashed or was stopped while this case was running |
| `= done`   | finished with exactly these inputs; skipped |

`simplan plan --detailed-exitcode` exits 2 when there's work to do, for CI.

## State, results, and crashes

- `.simplan/state.json` holds one record per case: status, fingerprint, input components, outputs,
  runtime and attempt count. A serial number rises on every write. Writes are atomic.
- `.simplan/history/` keeps a snapshot of the state at the start and end of every apply.
- `results.csv` (and `results.parquet` if pandas + pyarrow are installed) has one row per case in the current study.
- **Crash recovery.** If apply is killed, the next apply takes over the stale lock and marks interrupted cases `resume`.
  Each finished case also writes `runs/<id>/.simplan_done.json`, so a case that finished just before the crash is adopted rather than rerun.
  Ctrl-C stops running cases cleanly and marks them interrupted.
- Only one apply per study at a time (`.simplan/apply.lock`).

## Validation: NACA 0012 vs NASA TMR

`examples/naca0012_tmr/` runs the NASA Turbulence Modeling Resource 2D NACA 0012 validation case
(SA model, M 0.15, Re 6 million, α = 0, 10, 15°) on two of TMR's grids, **225×65 and 449×129**, with the grid as
a study parameter (6 cases, about 30 minutes on 4 cores). It compares against CFL3D's published SA results
on the 897×257 grid:

```bash
cd examples/naca0012_tmr
python fetch_grid.py        # 5 MB, checksum-verified
simplan apply --yes
python compare.py
```

Pass criteria:
- **Lift** on 449×129 within 2% of CFL3D (|CL| < 0.005 at 0°).
- **Drag**, Richardson-extrapolated from the two grids assuming second order, within 5% of CFL3D.

A first single-grid drag tolerance failed and was replaced; [VALIDATION.md](VALIDATION.md) has the history and the numbers.

## Tests

```bash
pip install -e .[test]
pytest                       # engine tests (no SU2) + SU2 acceptance tests if SU2 is found
pytest -m "not slow"         # skip the NASA TMR sweep (~2 min total for the rest)
```

The five acceptance tests (`tests/test_acceptance.py`):

1. NACA 0012 sweep vs NASA TMR (marked `slow`; about 30 minutes the first time, instant after that because
   simplan skips finished cases). Lift passes at all three angles. Grid-extrapolated drag passes at 0° and 10°.
   **At 15° it is a known, documented expected failure (`xfail`)** until the 897×257 grid is run; see VALIDATION.md.
2. Re-planning after apply shows zero changes, and re-applying runs nothing.
3. Editing one parameter value re-runs only the case it affects.
4. Killing apply with SIGKILL mid-run, then re-applying, completes the study without redoing finished cases.
5. The same study in two folders gives identical case IDs and bit-identical results (1 thread).

What's **not** tested yet: running on a different machine or a cluster (that comes with the SLURM backend), and Windows.
simplan is plain Python and should run on Windows, but v0 was developed and tested on Linux.

## Roadmap

1. SLURM backend (sbatch arrays, per-case resources) with the same plan/apply/state.
2. OpenFOAM adapter (dictionary templating, mesh reuse with blockMesh/snappyHexMesh).
3. OpenMDAO bridge: a driver that calls `apply` for a design of experiments.
4. Remote state (S3 / shared drive) for teams.

## Credits

NACA 0012 grids: NASA Turbulence Modeling Resource grid family, in SU2 format from
[su2code/TestCases](https://github.com/su2code/TestCases). Reference data: NASA TMR
([naca0012_val_sa](https://turbmodels.larc.nasa.gov/naca0012_val_sa.html)).

MIT License.
