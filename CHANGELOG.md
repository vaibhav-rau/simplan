# Changelog

What changed, and what testing found along the way. Dates match the commit history.

## 0.2.0 (2026-12-19)
- Local runs no longer oversubscribe the machine: if concurrency x threads is more than the core count,
  fewer cases run at once (with a note). Found by running the quickstart on a 2-core machine, where
  2 cases x 2 threads made cases several times slower and 2 of 4 hit the 20-minute timeout.
- README: a real recording of the quickstart replaces the hand-written sample plan, which wrongly showed
  a `case.cfg` edit rerunning only one case (a config edit reruns every case).
- Packaging: version 0.2.0, PyPI metadata, and a publish workflow (PyPI trusted publishing on each GitHub release).
- Continuous integration: the test suite, including real SU2 runs, runs on every push on Python 3.10
  and 3.15. The minimum Python is now 3.10 (3.9 reached end of life in October 2025).
- Re-ran the convergence case from scratch: with 4 OpenMP threads the residual still crosses 1e-9 at
  iteration 147 with drag 21% high, as documented; with 2 threads it crosses at 150 with drag 16% high.
  Added to VALIDATION.md, with the chart in the README.
- README: how the drift check relates to a solver's own Cauchy convergence criterion.
- New `at: band` output: (max − min) over the window, relative to the window's mean. Unlike the
  two-point `drift`, it catches an oscillating force that ends near where it started the window.
- New `floor:` for `drift` and `band`, so a near-zero quantity (lift at 0°) doesn't divide by ~0.
- README: how simplan compares to Snakemake, signac and AiiDA, and what it adds.
- README: case IDs match across machines only with the same SU2 binary; thread count is not fingerprinted.

## 0.1.0 (2026-12-17): first public release

### 2026-12-16: verified on a real SLURM cluster
Ran the SLURM backend against a real SLURM 23.11 (slurmctld, slurmd, slurmdbd accounting, account and
QOS enforcement) instead of only the mock. Everything in "What has been tested" in the README passed:
real SU2 jobs, the concurrency limit, timeouts, reattaching after a killed `apply`, Ctrl-C, a node going
down mid-job, external `scancel`, environment modules, MPI through `srun`, and Apptainer.

That testing found and fixed:
- **Modules silently not loading** when `apply` ran from a non-login shell; the job printed
  `module: command not found` and carried on. The job script now loads the module system itself and
  stops with a clear error if a module is missing.
- **A finished job reported as "vanished"** when SLURM accounting (`sacct`) was down; the case would have
  rerun. simplan now recognises a finished job from its own exit-code file.
- **Oversubscribed cores accepted silently** (`solver.threads` larger than `cpus_per_task`); now rejected.
- **A meaningless drift value** when a run was shorter than the drift window (it compared against the
  initial guess and reported drift = 155). Now a clear error.

### 2026-12-15: Windows
Checked by hand on Windows (PowerShell 5.1, Python 3.11, SU2 8.6.0 win64): quickstart, re-plan, a study
path with spaces, resume after a hard kill, and Ctrl-C. Found and fixed:
- **Ctrl-C recorded cases as `failed` instead of `interrupted`**, and could leave an SU2 process running.
  In a terminal, Ctrl-C reaches the solver at the same moment as simplan; the solver's exit code
  (0xC000013A) is now recognised, and a case launched in that instant is cancelled.
- `pip install` warnings from a deprecated license field that would become errors in February 2027.

### 2026-12-12: SLURM backend (mock-tested)
Each case runs as one `sbatch` job, polled with `squeue`/`sacct`, with retries for failures and timeouts,
a concurrency limit, and reattachment to running jobs after a crash. Tested against a mock SLURM.

### 2026-12-12: core
`init`, `plan`, `apply`, `show`; per-case fingerprints, a versioned state file, results tables and crash
resume; SU2 adapter; NACA 0012 validation against NASA TMR data.

The validation found the problem simplan's drift check now catches: with a residual stopping rule of
1e-9, SU2 reported "Exit Success" at iteration 147 with drag still 21% above its converged value. A
second drag tolerance (single-grid, 15%) also failed at 15 degrees and was replaced by a grid-extrapolated
one; the 15-degree case remains a documented expected failure. Details in [VALIDATION.md](VALIDATION.md).
