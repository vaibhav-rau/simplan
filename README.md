# simplan

[![tests](https://github.com/vaibhav-rau/simplan/actions/workflows/tests.yml/badge.svg)](https://github.com/vaibhav-rau/simplan/actions/workflows/tests.yml) [![PyPI](https://img.shields.io/pypi/v/simplan)](https://pypi.org/project/simplan/)

**Terraform-style plan/apply for simulation studies.** Declare a study in one YAML file
(template case, parameters, design of experiments, mesh, outputs). `simplan plan` shows
which cases are new, changed, failed or already done, and why, before you spend any compute.
`simplan apply` runs them in parallel, records every case in a versioned state file, writes one
results table, and picks up where it stopped after a crash.

Scope: **SU2 only**, on your own machine or on a **SLURM cluster** (tested on a real single-node SLURM 23.11, not yet on a production cluster; see below). OpenFOAM and an OpenMDAO bridge come next.

![simplan quickstart: init, plan, apply four real SU2 cases, show the results table, then re-plan after adding an angle and after editing case.cfg](https://raw.githubusercontent.com/vaibhav-rau/simplan/main/docs/images/demo.gif)

*A real recording of the quickstart below (SU2 8.6.0, 2-core machine; the 7-minute apply is sped up). Adding
α = 20° plans one new case; editing `case.cfg` reruns every case, and the plan says why.*

## Why simplan

**Because "the solver exited cleanly" is not the same as "the answer is converged", and a pile of
shell scripts can't tell the difference.**

While validating simplan's own NACA 0012 example against NASA's reference data, the first case setup used a
common stopping rule: stop when the density residual drops below 1e-9. At 0° angle of attack SU2 hit that at
**iteration 147, exited with "Exit Success", and reported a drag coefficient 21% above its converged value.**
Across the sweep, drag came out 18–23% above NASA's reference values. Nothing in the logs looked wrong. A sweep script would have
written those numbers straight into a results table, and they would have gone into a report.

![Residual vs drag convergence for NACA 0012 in SU2: the residual drops below 1e-9 at iteration 147 while drag is still 21% above its converged value](https://raw.githubusercontent.com/vaibhav-rau/simplan/main/docs/images/convergence.png)

*SU2 8.6.0, SA model, NACA 0012 at 0°, NASA TMR 449×129 grid, 4 OpenMP threads (as in the example). With a different thread count the crossing moves by a few iterations; see [VALIDATION.md](VALIDATION.md).*

simplan catches this with a **drift check**. You declare an output as how much a quantity still moved over
its last N iterations, and put a limit on it:

```yaml
outputs:
  - {name: CD, column: CD}                                  # final value from SU2's history file
  - {name: CD_drift, column: CD, at: drift, window: 500}    # |CD_end - CD_500_iters_earlier| / |CD_end|
checks:
  - {output: CD_drift, max: 0.005}   # fail the case if drag still moved > 0.5% over the last 500 iterations
```

A case that stops early with drag still drifting is marked **failed**, not succeeded. It is kept out of the
"done" set, shown as `retry` in the next `simplan plan`, and flagged in `results.csv`. In the NACA example it
turned a silent 21% error into a red line. The full story, with numbers, is in [VALIDATION.md](VALIDATION.md).

**Isn't this what a Cauchy criterion is for?** Yes. SU2 can stop on force convergence itself (for example
`CONV_FIELD= DRAG` with `CONV_CAUCHY_EPS`), and if every case in a campaign is set up that way, the solver
will not stop early. The drift check is the same idea applied from the outside: it reads each case's
history after the run, works the same way for any solver that writes one, and turns a miss into a
recorded failure that the next `apply` retries. It is a safety net for campaigns, not a new convergence
criterion.

The rest is the bookkeeping that sweeps usually get wrong:

- `plan` shows exactly which cases will run and why (new point, changed config, changed mesh, a different solver build, failed last time) before you spend compute.
- Each case is fingerprinted by everything that affects its answer, so editing one value reruns only the cases it touches.
- Crashes, Ctrl-C, killed login sessions and cluster job failures all resume without redoing finished work.

## 5-minute quickstart

You need Python 3.10+ and SU2 (tested with SU2 8.6.0).

1. **Install SU2.** Download the build for your OS from
   [su2code.github.io/download](https://su2code.github.io/download.html) (or the
   [GitHub releases](https://github.com/su2code/SU2/releases)), unzip it, and either add its
   `bin` folder to your PATH or point simplan at it:
   ```bash
   export SIMPLAN_SU2_CFD=/path/to/SU2/bin/SU2_CFD        # macOS / Linux
   setx SIMPLAN_SU2_CFD C:\path\to\SU2\bin\SU2_CFD.exe     # Windows (new terminal after)
   ```
2. **Install simplan:**
   ```bash
   pip install simplan         # add [parquet] for results.parquet as well as results.csv
   ```
   (Or `pip install -e .` from a clone of this repo to work on simplan itself.)
3. **Create the example study** (NACA 0012, SA RANS, α = 0, 5, 10, 15°):
   ```bash
   simplan init naca && cd naca
   ```
4. **Plan, then apply:**
   ```bash
   simplan plan
   simplan apply          # asks to confirm; --yes to skip
   ```
   Each case runs 2000 SU2 iterations; the whole sweep takes about 3 to 6 minutes on a 4-core machine
   (about 20 on 2 cores: simplan runs fewer cases at once when the machine has fewer cores).
5. **Look at the results**:
   ```bash
   simplan show           # table; --format csv|json
   ```
   `results.csv` has one row per case: parameters, outputs, status, runtime.
6. **Change something and re-plan.** In `study.yaml`, change `aoa: {range: [0, 15], step: 5}` to `{range: [0, 20], step: 5}`, or edit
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
  - `at: drift` compares two points: the last value and the value `window` iterations earlier.
  - `at: band` uses the whole window: (max − min) over the last `window` iterations, divided by the window's mean.
    It also catches a quantity that oscillates and happens to end near where it was `window` iterations ago,
    which `drift` can miss. Prefer `band` for anything that might oscillate.
  - `floor: x` divides by at least `x`. Use it for a quantity near zero, such as lift at 0°, where a tiny
    wobble would otherwise look like a huge relative change: `{name: CL_band, column: CL, at: band, window: 500, floor: 0.01}`.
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
Absolute paths are not part of it, so the same study gives the same IDs in any folder, and on another
machine too as long as it uses the same SU2 binary (a different build has a different hash, so its cases get new IDs).
The thread count is not part of it: OpenMP sums in a different order with a different thread count, so the last
digits of a result can differ, and the drift check is what tells you whether that matters.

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

## Running on a SLURM cluster

Set `backend.kind: slurm`. Each case becomes one `sbatch` job; simplan polls `squeue`/`sacct`, holds at most
`concurrency` jobs in the queue at once, and records each job ID in the state file. `plan`, `apply`, the
fingerprints and the results are the same as with the local backend. Backend settings are **not** part of
the fingerprint, so you can run some cases locally and the rest on the cluster, or raise a time limit, without
rerunning anything that already succeeded.

```yaml
backend:
  kind: slurm
  concurrency: 20              # max jobs queued/running at once
  account: gts-yourpi          # REQUIRED on PACE: your charge account (run `pace-quota` to list yours)
  qos: inferno                 # PACE: inferno (charged, normal priority) or embers (free, preemptible)
  partition: null              # only if your site needs one (null = not set)
  cpus_per_task: 8             # defaults to solver.threads; keep them equal
  mem: 16G                     # optional
  time_limit: "02:00:00"       # per case, HH:MM:SS or D-HH:MM:SS
  modules: []                  # optional: `module purge`, then `module load` each, in every job (e.g. [gcc/12.3.0])
  setup: []                    # optional extra shell lines, e.g. ["source ~/su2/env.sh"]
  container: null              # or {image: su2.sif, runtime: apptainer, args: "--bind /storage"}
  launcher: null               # MPI builds: "srun --mpi=pmi2" with ntasks > 1 (keep solver.threads 1)
  sbatch_args: []              # anything else, e.g. ["--constraint=intel", "--exclusive"]
  poll_seconds: 30             # how often to ask squeue/sacct; don't go below ~15 on a shared cluster
  lost_after_seconds: 300      # how long a job may be missing from both squeue and sacct before it counts as failed
```

The job script for each case is written to `runs/<case>/simplan_job.sh`, so you can read or `sbatch` it by
hand. The solver's output goes to `runs/<case>/solver.log` and SLURM's own output to `slurm-<jobid>.out`.

**Failures.** A job that ends `FAILED`, `TIMEOUT`, `NODE_FAIL`, `PREEMPTED`, `OUT_OF_MEMORY` or
`CANCELLED` (by someone else) marks its case `failed`, and the next `apply` retries it. A job that finishes
but whose results fail a check (for example the drift check) also counts as failed. For a timeout, raise
`time_limit` and re-apply: only the failed cases run.

**Your login session dropping is fine.** Jobs keep running. The next `simplan apply` reattaches to jobs that
are still queued or running, adopts ones that finished meanwhile, and resubmits only those that died.
**Ctrl-C** is different: it `scancel`s the study's running jobs, and the next `apply` resubmits them.

### What to set up on Georgia Tech PACE (Phoenix)

1. **Put the study on storage the compute nodes can see**, e.g. your project or scratch space, not `/tmp`.
   simplan writes case folders there and the jobs `cd` into them.
2. **Install simplan on the login node:** `pip install --user git+https://github.com/vaibhav-rau/simplan`
   (or clone it and `pip install --user -e .`). It only needs Python 3.10+ and PyYAML.
3. **Make SU2 findable when you run `simplan`.** simplan resolves the solver on the login node and puts its
   absolute path in each job script. Pick one:
   - `module load` the SU2 module, if your site has one, **before** running simplan, *and* list the same module under `modules:` so the job loads its libraries; or
   - build or download SU2 into your home or project space and `export SIMPLAN_SU2_CFD=/path/to/SU2_CFD`; or
   - use an Apptainer image via `container:`. The image's hash then replaces the binary's in the fingerprint.
4. **Set `account`.** Run `pace-quota` to see your charge accounts. Set `qos` to `inferno`, or to `embers` for
   free, low-priority, preemptible runs. With embers, preempted cases come back as failed and are retried on
   the next apply.
5. **Match `cpus_per_task` to `solver.threads`.** The current SU2 command is OpenMP (`SU2_CFD -t N`) on one node.
6. **Run apply inside `tmux` or `screen`** on the login node. `simplan apply` stays running while it polls.
   If you get disconnected, log back in, `cd` to the study and run `simplan apply` again.
7. **Try one case first:** set `concurrency: 1` and a short `time_limit`, or use a one-value parameter, and check
   that `runs/<case>/solver.log` looks right before submitting the whole sweep.

Not used under SLURM: `solver.timeout_minutes` (use `time_limit`).

### What has been tested, and what hasn't

Besides the mock SLURM in the test suite, the backend was run against a **real SLURM 23.11** (one node with
`slurmctld`, `slurmd` and `slurmdbd`/MariaDB accounting, enforcing accounts and QOS the way PACE does):

- A one-case SU2 study (the PACE smoke test) ran as a real job under `--account`/`--qos`, with the same
  CL and CD as a local run, and a re-plan showed nothing to run.
- Concurrency limit held (peak 2 of 2, from `sacct` start/end times).
- A SLURM `TIMEOUT` became `retry`; raising `time_limit` and re-applying succeeded.
- Killing `apply` with SIGKILL left the jobs running; re-apply reattached to them, and nothing was resubmitted.
- Jobs that finished while `apply` was dead were adopted from `sacct` without rerunning.
- Ctrl-C `scancel`led the jobs (`CANCELLED` in `sacct`); the next apply resubmitted.
- A node taken `DOWN` mid-job: SLURM requeued the job, simplan kept waiting, and the case succeeded.
- A job `scancel`led by someone else became `retry` and succeeded on re-apply.
- **Environment modules (Lmod):** `modules:` loaded an SU2 module inside the job, also when `apply` ran from
  a plain non-login shell (the job script loads the module system itself if `module` is missing). A module
  that doesn't exist fails the job at once with `module load ... failed`, shown in `plan`.
- **MPI:** the official MPICH build of SU2 ran as 2 MPI ranks with `ntasks: 2` and `launcher: "srun --mpi=pmi2"`.
- **Accounting outage:** with `slurmdbd` stopped for 150 s (so `sacct` errors once a job leaves `squeue`),
  a finished job was still recognised from its exit-code file and the case succeeded.
- **Apptainer:** an SU2 image ran with `container: {image: su2.sif, args: "--userns"}` and no SU2 on the
  host, giving the same results as the native build; rebuilding the image marks cases to rerun.

Not tested yet:

- **PACE itself**: its scheduler settings, storage, queue times and preemption on `embers`.
- **Multi-node MPI** (`nodes > 1`): the test cluster had one node.
- **Job arrays.** Each case is its own job. Fine for tens to a few hundred cases. A very large sweep may hit your site's per-user job limit; keep `concurrency` under it.
- **Running the SLURM backend from Windows.** The backend runs SLURM commands on the machine where `simplan` runs, which is a Linux login node in practice.

## How this compares to workflow tools

General workflow and data tools already do parts of this, and do them well. If you use one, you may not need simplan.

- **Snakemake** (and similar DAG engines) reruns a step when its inputs, parameters, code or software
  environment change, and runs on SLURM. It is more general than simplan: any pipeline, any tools.
- **signac** gives each parameter combination a directory named by a hash of its parameters, which is
  the same idea as simplan's case IDs, and has a workflow layer for HPC.
- **AiiDA** records full provenance graphs for simulation codes and is built for high-throughput work.

What simplan adds is narrower and specific to CFD campaigns:

- One declarative study file for a sweep (parameters, design of experiments, mesh, outputs, checks),
  with no workflow code to write.
- A plan that explains each case in CFD terms before anything runs: new point, changed config, changed
  mesh, a different solver build, failed or interrupted last time.
- Solver-aware output extraction, and convergence checks (`drift`, `band`) that mark a case **failed**
  instead of done, so a case that stopped early can't land in the results table.

If your group already runs everything through Snakemake or signac, the drift and band checks are the part
worth borrowing; they are a few lines of Python in `src/simplan/extract.py`.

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

SLURM backend tests (`tests/test_slurm.py`, against the mock SLURM, about 1.5 minutes): same case IDs and
outputs as local; job script contents; never more than `concurrency` jobs running; a node failure and a timeout
both become `retry` and succeed on re-apply; a SIGKILLed apply reattaches to still-running jobs and adopts
finished ones without resubmitting anything; Ctrl-C cancels jobs and the next apply resubmits; config errors;
and SU2 through the mock is bit-identical with local.

**Windows** (PowerShell 5.1, Python 3.11, SU2 8.6.0 win64-omp) was checked by hand: the quickstart, a re-plan
with zero changes, a study folder whose path contains spaces, a killed apply that resumes, and Ctrl-C (cases
marked interrupted, no solver left running). The automated test suite runs on Linux; the SLURM tests need POSIX.

What's **not** tested yet: PACE or another production cluster (see "Running on a SLURM cluster").

## Roadmap

1. Real-cluster validation of the SLURM backend on PACE; job arrays for very large sweeps.
2. OpenFOAM adapter (dictionary templating, mesh reuse with blockMesh/snappyHexMesh).
3. OpenMDAO bridge: a driver that calls `apply` for a design of experiments.
4. Remote state (S3 / shared drive) for teams.

## Credits

NACA 0012 grids: NASA Turbulence Modeling Resource grid family, in SU2 format from
[su2code/TestCases](https://github.com/su2code/TestCases). Reference data: NASA TMR
([naca0012_val_sa](https://turbmodels.larc.nasa.gov/naca0012_val_sa.html)).

MIT License.
