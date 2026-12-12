"""apply: run every case the plan marks, in parallel, recording state as it goes."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path

from simplan.extract import extract, run_checks
from simplan.planner import DONE_MARKER, TO_RUN, UNCHANGED, fmt_params, make_plan, render_plan
from simplan.render import render
from simplan.results import write_results
from simplan.solvers import su2
from simplan.state import ApplyLock, State, atomic_write, now

LOG = "solver.log"


class Aborted(Exception):
    pass


def _say(*args) -> None:
    print(*args, flush=True)


def _place(src: Path, dst: Path) -> None:
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)


def _fresh_dir(d: Path) -> None:
    if d.exists():
        trash = d.parent / ".trash" / f"{d.name}-{int(time.time() * 1000)}"
        trash.parent.mkdir(parents=True, exist_ok=True)
        os.replace(d, trash)
        shutil.rmtree(trash, ignore_errors=True)
    d.mkdir(parents=True)


def _build_mesh(study, mesh: dict, out) -> Path:
    """Run a mesh command once per recipe; reuse it for every case that shares it."""
    d = study.state_dir / "meshes" / mesh["key"]
    target = d / mesh["recipe"]["output"]
    if (d / "DONE").exists() and target.exists():
        return target
    _fresh_dir(d)
    for p in study.mesh["inputs"]:
        shutil.copy2(p, d / p.name)
    out(f"  building mesh {mesh['key']}: {mesh['command']}")
    with open(d / "mesh.log", "w") as log:
        rc = subprocess.call(mesh["command"], shell=True, cwd=d, stdout=log, stderr=subprocess.STDOUT)
    if rc != 0 or not target.exists():
        raise RuntimeError(f"mesh command failed (exit {rc}); see {d / 'mesh.log'}")
    (d / "DONE").write_text(now())
    return target


def apply(study, assume_yes: bool = False, concurrency: int | None = None,
          out=_say, confirm=input) -> int:
    with ApplyLock(study.state_dir):
        state = State(study.state_dir, study.name)
        plan = make_plan(study, state, holding_lock=True)
        out(render_plan(plan, state))

        # Adopt cases that finished on disk but never reached the state file.
        adopted = [c for c in plan.cases if c.action == UNCHANGED and c.recovered]
        for c in adopted:
            r = c.recovered
            state.cases[c.case_id] = _record(c, "succeeded", outputs=r.get("outputs"),
                                             runtime_s=r.get("runtime_s"), finished=r.get("finished"),
                                             attempts=state.cases.get(c.case_id, {}).get("attempts", 1))
        if adopted:
            state.save()

        todo = plan.to_run
        if not todo:
            write_results(study, state, plan)
            return 0
        if not assume_yes:
            if not sys.stdin.isatty():
                out("Refusing to run without confirmation; pass --yes.")
                return 1
            ans = confirm(f"\nRun {len(todo)} case(s)? [y/N] ").strip().lower()
            if ans not in ("y", "yes"):
                out("Cancelled.")
                return 1

        state.snapshot("before-apply")
        conc = concurrency or study.backend["concurrency"]
        lock = threading.Lock()
        procs = set()
        abort = threading.Event()
        done_count = [0]

        meshes = {}
        for c in todo:
            if c.mesh and c.mesh["kind"] == "command" and c.mesh["key"] not in meshes:
                try:
                    meshes[c.mesh["key"]] = _build_mesh(study, c.mesh, out)
                except RuntimeError as e:
                    meshes[c.mesh["key"]] = e

        for c in todo:
            prev = state.cases.get(c.case_id, {})
            state.cases[c.case_id] = _record(c, "pending", attempts=prev.get("attempts", 0))
        state.save()

        def run_case(c):
            d = study.runs_dir / c.case_id
            rec_prev = state.cases.get(c.case_id, {})
            with lock:
                if abort.is_set():
                    return
                state.cases[c.case_id] = _record(c, "running", attempts=rec_prev.get("attempts", 0) + 1,
                                                 started=now(), pid=os.getpid(), host=socket.gethostname())
                state.save()
            t0 = time.time()
            status, error, outputs = "failed", "", {}
            try:
                _fresh_dir(d)
                _prepare(study, c, d, meshes)
                cmd, env, shell = _command(study, plan, c)
                tmo = study.solver.get("timeout_minutes")
                with open(d / LOG, "w") as log:
                    p = subprocess.Popen(cmd, cwd=d, stdout=log, stderr=subprocess.STDOUT,
                                         env=env, shell=shell)
                    with lock:
                        procs.add(p)
                    try:
                        rc = p.wait(timeout=tmo * 60 if tmo else None)
                    except subprocess.TimeoutExpired:
                        p.kill()
                        p.wait()
                        rc = None
                    finally:
                        with lock:
                            procs.discard(p)
                if abort.is_set():
                    raise Aborted()
                log_text = (d / LOG).read_text(errors="replace")
                if rc is None:
                    ok, error = False, f"timed out after {tmo} min"
                elif study.solver["kind"] == "su2":
                    ok, error = su2.judge(rc, log_text)
                else:
                    st = study.solver.get("success_text")
                    ok = rc == 0 and (st is None or st in log_text)
                    error = "" if ok else f"command exited {rc}" + ("" if st is None or st in log_text
                                                                     else f" without '{st}'")
                outputs, errs = extract(study.outputs, d, study.solver["history"], LOG)
                if ok and errs:
                    ok, error = False, "; ".join(errs)
                if ok:
                    bad = run_checks(study.checks, outputs)
                    if bad:
                        ok, error = False, "check failed: " + "; ".join(bad)
                status = "succeeded" if ok else "failed"
            except Aborted:
                status, error = "interrupted", "stopped by Ctrl-C"
            except Exception as e:  # keep going with the other cases
                status, error = "failed", f"{type(e).__name__}: {e}"
            rt = time.time() - t0
            if status == "succeeded":
                atomic_write(d / DONE_MARKER, json.dumps({
                    "fingerprint": c.fingerprint, "outputs": outputs, "runtime_s": rt,
                    "finished": now(), "params": c.params}, indent=1))
            with lock:
                state.cases[c.case_id] = _record(c, status, outputs=outputs, runtime_s=rt, error=error,
                                                 attempts=state.cases[c.case_id].get("attempts", 1),
                                                 started=state.cases[c.case_id].get("started"),
                                                 finished=now())
                state.save()
                done_count[0] += 1
                shown = "  ".join(f"{k}={v:.6g}" for k, v in outputs.items() if isinstance(v, float))
                msg = f"[{done_count[0]}/{len(todo)}] {c.case_id}  {fmt_params(c.params)}  {status}"
                msg += f"  {shown}" if shown else ""
                msg += f"  ({rt:.1f} s)" + (f"  -- {error}" if error and status != "succeeded" else "")
                out(msg)

        out("")
        pool = ThreadPoolExecutor(max_workers=conc)
        futures = [pool.submit(run_case, c) for c in todo]
        try:
            pending = set(futures)
            while pending:
                _, pending = wait(pending, timeout=0.5, return_when=FIRST_COMPLETED)
        except KeyboardInterrupt:
            abort.set()
            out("\nStopping: terminating running cases...")
            with lock:
                for p in list(procs):
                    p.terminate()
            pool.shutdown(wait=True, cancel_futures=True)
            with lock:
                for c in todo:
                    if state.cases[c.case_id]["status"] == "running":
                        state.cases[c.case_id]["status"] = "interrupted"
                state.save()
            state.snapshot("interrupted")
            write_results(study, state, plan)
            out("Interrupted. Run `simplan apply` again to resume.")
            return 130
        pool.shutdown(wait=True)
        state.save()
        state.snapshot("after-apply")
        files = write_results(study, state, plan)
        failed = [c for c in todo if state.cases[c.case_id]["status"] != "succeeded"]
        out(f"\nApply complete: {len(todo) - len(failed)} succeeded, {len(failed)} failed. "
            f"Results: {', '.join(f.name for f in files)}  (state serial {state.serial})")
        return 0 if not failed else 1


def _record(c, status, **kw) -> dict:
    rec = {"status": status, "params": c.params, "point_key": c.point_key,
           "fingerprint": c.fingerprint, "components": c.components}
    rec.update({k: v for k, v in kw.items() if v is not None})
    return rec


def _prepare(study, c, d: Path, meshes: dict) -> None:
    render_names = ({study.solver["config"]} if study.solver["kind"] == "su2"
                    else set(study.solver.get("render", [])))
    for src in sorted(study.template.rglob("*")):
        rel = src.relative_to(study.template)
        if any(part in (".git", "__pycache__") for part in rel.parts):
            continue
        dst = d / rel
        if src.is_dir():
            dst.mkdir(parents=True, exist_ok=True)
        elif rel.as_posix() in render_names:
            text = src.read_text(encoding="utf-8")
            if study.solver["kind"] == "su2":
                text = c.config_text
            else:
                text = render(text, c.params, rel.as_posix())
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_text(text, encoding="utf-8")
        else:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
    if c.mesh:
        if c.mesh["kind"] == "file":
            _place(c.mesh["path"], d / c.mesh["name"])
        else:
            m = meshes[c.mesh["key"]]
            if isinstance(m, Exception):
                raise m
            _place(m, d / c.mesh["name"])
    (d / "case.json").write_text(json.dumps({"case_id": c.case_id, "fingerprint": c.fingerprint,
                                             "params": c.params, "components": c.components},
                                            indent=1, default=str))


def _command(study, plan, c):
    env = dict(os.environ)
    threads = study.solver["threads"]
    env["OMP_NUM_THREADS"] = str(threads)
    if study.solver["kind"] == "su2":
        return su2.command(plan.executable, study.solver["config"], threads), env, False
    cmd = render(study.solver["run"], c.params, "solver.run")
    return cmd, env, True
