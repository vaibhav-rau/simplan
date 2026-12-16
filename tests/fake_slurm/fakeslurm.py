"""A tiny stand-in for SLURM so the slurm backend can be tested on any POSIX machine.

Spool directory: $FAKE_SLURM_DIR. Commands (installed as shims on PATH by the tests):
  sbatch --parsable SCRIPT    -> prints a job id; runs SCRIPT detached, enforcing #SBATCH --time
  squeue -h -j ID -o %T       -> PENDING/RUNNING while active, nothing once finished
  sacct -n -X -P -j ID -o State,ExitCode -> e.g. COMPLETED|0:0, TIMEOUT|0:15
  scancel ID                  -> kills the job, state CANCELLED
  fakeslurm.py fail ID        -> test helper: kill the job like a node failure (NODE_FAIL)
Jobs run in their own sessions, so they outlive the process that submitted them, as on a cluster.
"""

import fcntl
import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

SPOOL = Path(os.environ["FAKE_SLURM_DIR"])
JOBS = SPOOL / "jobs"
ACTIVE = ("PENDING", "RUNNING")


class Lock:
    def __enter__(self):
        SPOOL.mkdir(parents=True, exist_ok=True)
        self.f = open(SPOOL / "lock", "w")
        fcntl.flock(self.f, fcntl.LOCK_EX)

    def __exit__(self, *a):
        fcntl.flock(self.f, fcntl.LOCK_UN)
        self.f.close()


def load(jid):
    return json.loads((JOBS / f"{jid}.json").read_text())


def save(jid, job):
    tmp = JOBS / f"{jid}.json.tmp"
    tmp.write_text(json.dumps(job))
    os.replace(tmp, JOBS / f"{jid}.json")


def to_seconds(t):
    days = 0
    if "-" in t:
        d, t = t.split("-", 1)
        days = int(d)
    parts = [int(x) for x in t.split(":")]
    if len(parts) == 1:
        secs = parts[0] * 60                      # plain number = minutes
    elif len(parts) == 2:
        secs = parts[0] * 60 + parts[1]           # MM:SS
    else:
        secs = parts[0] * 3600 + parts[1] * 60 + parts[2]
    return days * 86400 + secs


def sbatch(args):
    script = Path(args[-1]).resolve()
    directives = dict(re.findall(r"^#SBATCH\s+--([\w-]+)=(.*)$", script.read_text(), re.M))
    with Lock():
        JOBS.mkdir(parents=True, exist_ok=True)
        n = int((SPOOL / "next_id").read_text()) if (SPOOL / "next_id").exists() else 1000
        (SPOOL / "next_id").write_text(str(n + 1))
        with open(SPOOL / "sbatch.log", "a") as f:
            f.write(f"{n} {script}\n")
        save(n, {"state": "PENDING", "script": str(script), "cwd": os.getcwd(),
                 "directives": directives, "exit": "0:0"})
    subprocess.Popen([sys.executable, __file__, "_run", str(n)], cwd=os.getcwd(),
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True)
    print(f"{n}" if "--parsable" in args else f"Submitted batch job {n}")


def _run(jid):
    time.sleep(float(os.environ.get("FAKE_SLURM_PENDING_S", "0.3")))
    with Lock():
        job = load(jid)
        if job["state"] != "PENDING":
            return
        out = open(Path(job["cwd"]) / f"slurm-{jid}.out", "w")
        child = subprocess.Popen(["bash", job["script"]], cwd=job["cwd"], stdout=out,
                                 stderr=subprocess.STDOUT, start_new_session=True)
        job.update(state="RUNNING", pid=os.getpid(), child=child.pid)
        save(jid, job)
        running = sum(1 for p in JOBS.glob("*.json") if json.loads(p.read_text())["state"] == "RUNNING")
        mx = int((SPOOL / "max_running").read_text()) if (SPOOL / "max_running").exists() else 0
        (SPOOL / "max_running").write_text(str(max(mx, running)))
    limit = to_seconds(job["directives"].get("time", "60"))
    try:
        rc = child.wait(timeout=limit)
        final, code = ("COMPLETED", "0:0") if rc == 0 else ("FAILED", f"{rc}:0")
    except subprocess.TimeoutExpired:
        os.killpg(child.pid, signal.SIGKILL)
        child.wait()
        final, code = "TIMEOUT", "0:15"
    with Lock():
        job = load(jid)
        if job["state"] == "RUNNING":          # scancel / fail may already have set it
            job.update(state=final, exit=code)
            save(jid, job)


def squeue(args):
    jid = args[args.index("-j") + 1]
    try:
        st = load(jid)["state"]
    except FileNotFoundError:
        print("slurm_load_jobs error: Invalid job id specified", file=sys.stderr)
        sys.exit(1)
    if st in ACTIVE:
        print(st)


def sacct(args):
    if (SPOOL / "sacct_down").exists():          # test helper: accounting outage (slurmdbd down)
        sys.exit("sacct: error: slurm_persist_conn_open_without_init: failed to open persistent connection")
    jid = args[args.index("-j") + 1]
    try:
        job = load(jid)
    except FileNotFoundError:
        return
    print(f"{job['state']}|{job['exit']}")


def _kill(jid, state):
    with Lock():
        job = load(jid)
        if job["state"] not in ACTIVE:
            return
        job["state"] = state
        save(jid, job)
    for key in ("child", "pid"):
        if job.get(key):
            try:
                os.killpg(job[key], signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass


def main():
    cmd, args = sys.argv[1], sys.argv[2:]
    if cmd == "sbatch":
        sbatch(args)
    elif cmd == "_run":
        _run(args[0])
    elif cmd == "squeue":
        squeue(args)
    elif cmd == "sacct":
        sacct(args)
    elif cmd == "scancel":
        _kill(args[0], "CANCELLED")
    elif cmd == "fail":
        _kill(args[0], "NODE_FAIL")
    else:
        sys.exit(f"fakeslurm: unknown command {cmd}")


if __name__ == "__main__":
    main()
