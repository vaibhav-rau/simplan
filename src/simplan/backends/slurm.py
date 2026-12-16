"""Run each case as one SLURM batch job: sbatch to submit, squeue/sacct to watch, scancel to stop."""

from __future__ import annotations

import re
import shlex
import subprocess
import time
from pathlib import Path

EXITCODE_FILE = ".simplan_exitcode"
JOB_SCRIPT = "simplan_job.sh"
# States in which the job may still run or finish. Anything else that squeue/sacct
# reports is final; final states other than COMPLETED make the case fail (and retry next apply).
ACTIVE = {"PENDING", "RUNNING", "CONFIGURING", "COMPLETING", "REQUEUED", "REQUEUE_HOLD",
          "REQUEUE_FED", "RESIZING", "SUSPENDED", "STAGE_OUT", "SIGNALING", "RESV_DEL_HOLD"}
TIME_RE = re.compile(r"^(\d+-)?\d{1,2}(:\d{2}){0,2}$")


class SlurmError(RuntimeError):
    pass


class SlurmBackend:
    kind = "slurm"

    def __init__(self, study):
        b = study.backend
        self.b = b
        self.cmds = {"sbatch": "sbatch", "squeue": "squeue", "sacct": "sacct", "scancel": "scancel"}
        self.cmds.update(b.get("commands") or {})
        self.poll = float(b.get("poll_seconds", 30))
        self.lost_after = float(b.get("lost_after_seconds", 300))
        self.threads = study.solver["threads"]

    # ---- the job script -------------------------------------------------
    def script(self, case_id: str, d: Path, cmd, shell: bool, log_name: str) -> str:
        b = self.b
        cmd_str = cmd if shell else " ".join(shlex.quote(str(x)) for x in cmd)
        c = b.get("container")
        if c:
            cmd_str = f"{c.get('runtime', 'apptainer')} exec {c.get('args', '')} {shlex.quote(str(c['image']))} {cmd_str}"
            cmd_str = re.sub(r"\s+", " ", cmd_str)
        if b.get("launcher"):
            cmd_str = f"{b['launcher']} {cmd_str}"
        lines = ["#!/bin/bash", f"#SBATCH --job-name=simplan-{case_id}"]
        opt = {"partition": "--partition", "account": "--account", "qos": "--qos",
               "mem": "--mem", "constraint": "--constraint"}
        for key, flag in opt.items():
            if b.get(key):
                lines.append(f"#SBATCH {flag}={b[key]}")
        lines += [f"#SBATCH --nodes={b.get('nodes', 1)}",
                  f"#SBATCH --ntasks={b.get('ntasks', 1)}",
                  f"#SBATCH --cpus-per-task={b.get('cpus_per_task', self.threads)}",
                  f"#SBATCH --time={b.get('time_limit', '01:00:00')}",
                  "#SBATCH --output=slurm-%j.out"]
        lines += [f"#SBATCH {a}" for a in b.get("sbatch_args", [])]
        lines += ["", "# written by simplan; the case folder must be on a filesystem the compute nodes see",
                  f"cd {shlex.quote(str(d))} || exit 97", f"rm -f {EXITCODE_FILE}"]
        if b.get("modules"):
            # `module` only exists in the job if the submitting shell exported it (a login shell
            # with Lmod usually does; cron or a plain `bash -c` does not). Load it if missing.
            lines += ["if ! type module >/dev/null 2>&1; then",
                      "  # /etc/profile first: like a login shell, it also sets the site's MODULEPATH",
                      "  for f in /etc/profile /etc/profile.d/lmod.sh /etc/profile.d/modules.sh \\",
                      "           /usr/share/lmod/lmod/init/bash /usr/share/Modules/init/bash; do",
                      "    [ -f \"$f\" ] && . \"$f\" >/dev/null 2>&1 && type module >/dev/null 2>&1 && break",
                      "  done",
                      "fi",
                      "type module >/dev/null 2>&1 || { echo 'simplan: the module command is not available in this job' >&2; exit 98; }",
                      "module purge 2>/dev/null || true"]
            lines += [f"module load {shlex.quote(m)} || {{ echo 'simplan: module load {m} failed' >&2; exit 98; }}"
                      for m in b["modules"]]
        lines += list(b.get("setup", []))
        lines += [f"export OMP_NUM_THREADS={self.threads}",
                  f"{cmd_str} > {log_name} 2>&1",
                  "rc=$?",
                  f"echo $rc > {EXITCODE_FILE}",
                  "exit $rc", ""]
        return "\n".join(lines)

    # ---- talking to SLURM ----------------------------------------------
    def _run(self, args, cwd=None) -> subprocess.CompletedProcess:
        try:
            return subprocess.run(args, cwd=cwd, capture_output=True, text=True, timeout=120)
        except FileNotFoundError:
            raise SlurmError(f"'{args[0]}' not found. Run simplan on a SLURM login node, "
                             "or set backend.commands.") from None
        except subprocess.TimeoutExpired:
            return subprocess.CompletedProcess(args, 1, "", "timed out")

    def launch(self, case_id, d, cmd, env, shell, log_name):
        (d / JOB_SCRIPT).write_text(self.script(case_id, d, cmd, shell, log_name))
        r = self._run([self.cmds["sbatch"], "--parsable", JOB_SCRIPT], cwd=d)
        if r.returncode != 0:
            raise SlurmError(f"sbatch failed: {(r.stderr or r.stdout).strip()}")
        job_id = r.stdout.strip().split(";")[0].strip()
        if not job_id.isdigit():
            raise SlurmError(f"could not read a job id from sbatch output: {r.stdout!r}")
        return {"job_id": job_id, "dir": d}

    def handle_for(self, job_id: str, d: Path):
        return {"job_id": str(job_id), "dir": d}

    def info(self, handle) -> dict:
        return {"job_id": handle["job_id"]}

    def probe(self, job_id: str) -> str:
        """Current state from squeue, else sacct; 'UNKNOWN' if neither knows it (yet)."""
        r = self._run([self.cmds["squeue"], "-h", "-j", str(job_id), "-o", "%T"])
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.split()[0].strip().upper()
        r = self._run([self.cmds["sacct"], "-n", "-X", "-P", "-j", str(job_id), "-o", "State,ExitCode"])
        if r.returncode == 0 and r.stdout.strip():
            state = r.stdout.strip().splitlines()[0].split("|")[0]
            return state.split()[0].strip().upper()  # "CANCELLED by 123" -> CANCELLED
        return "UNKNOWN"

    def wait(self, handle, abort) -> tuple:
        job, d = handle["job_id"], handle["dir"]
        unknown_since = None
        while True:
            if abort.is_set():
                return None, "stopped by Ctrl-C"
            state = self.probe(job)
            if state in ACTIVE:
                unknown_since = None
            elif state == "UNKNOWN":
                # The job script writes the solver's exit code as its very last step, so if that
                # file exists the job has finished, even when accounting (sacct) is down or lagging.
                rc = _read_rc(d)
                if rc is not None:
                    return rc, ""
                # just submitted (not visible yet) or accounting lag; give it a while
                unknown_since = unknown_since or time.time()
                if time.time() - unknown_since > self.lost_after:
                    return None, f"SLURM job {job} vanished (neither squeue nor sacct know it)"
            else:
                rc = _read_rc(d)
                if state == "COMPLETED":
                    return (rc if rc is not None else 0), ""
                if state == "FAILED" and rc is not None:
                    return rc, ""   # the solver itself failed; let the solver adapter explain
                return None, f"SLURM job {job} ended {state}" + _slurm_out_hint(d, job)
            _sleep(self.poll, abort)

    def cancel(self, handle) -> None:
        self._run([self.cmds["scancel"], str(handle["job_id"])])


def _read_rc(d: Path):
    try:
        return int((d / EXITCODE_FILE).read_text().strip())
    except (OSError, ValueError):
        return None


def _sleep(seconds: float, abort) -> None:
    end = time.time() + seconds
    while time.time() < end and not abort.is_set():
        time.sleep(min(0.2, max(0.0, end - time.time())))


def validate(b: dict, err) -> None:
    allowed = {"kind", "concurrency", "partition", "account", "qos", "nodes", "ntasks", "cpus_per_task",
               "mem", "constraint", "time_limit", "modules", "setup", "container", "launcher",
               "sbatch_args", "poll_seconds", "lost_after_seconds", "commands"}
    unknown = set(b) - allowed
    if unknown:
        err(f"backend: unknown key(s) {sorted(unknown)} for slurm; allowed: {sorted(allowed)}")
    t = str(b.get("time_limit", "01:00:00"))
    if not TIME_RE.match(t):
        err(f"backend.time_limit '{t}' is not a SLURM time (e.g. 30, 02:00:00, 1-12:00:00)")
    for k in ("nodes", "ntasks", "cpus_per_task"):
        if k in b and (not isinstance(b[k], int) or b[k] < 1):
            err(f"backend.{k} must be a positive integer")
    for k in ("modules", "setup", "sbatch_args"):
        if k in b and not (isinstance(b[k], list) and all(isinstance(x, str) for x in b[k])):
            err(f"backend.{k} must be a list of strings")
    if "container" in b and not (isinstance(b["container"], dict) and "image" in b["container"]):
        err("backend.container needs at least 'image' (e.g. /storage/home/me/su2.sif)")
    for k in ("poll_seconds", "lost_after_seconds"):
        if k in b and (not isinstance(b[k], (int, float)) or b[k] <= 0):
            err(f"backend.{k} must be a positive number")
    if "commands" in b and not (isinstance(b["commands"], dict)
                                and set(b["commands"]) <= {"sbatch", "squeue", "sacct", "scancel"}):
        err("backend.commands may only set sbatch, squeue, sacct, scancel")


def _slurm_out_hint(d, job) -> str:
    """The last line of the job's SLURM output, which usually says why a job died early."""
    f = Path(d) / f"slurm-{job}.out"
    try:
        lines = [l.strip() for l in f.read_text(errors="replace").splitlines() if l.strip()]
    except OSError:
        return ""
    return f": {lines[-1][:200]} (see {f.name})" if lines else ""
