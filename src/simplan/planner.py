"""Work out each case's fingerprint and what apply would do with it."""

from __future__ import annotations

import json
import statistics
from dataclasses import dataclass, field
from pathlib import Path

from simplan.fingerprint import BinaryCache, digest, sha256_bytes, sha256_file, tree_files
from simplan.render import placeholders, render
from simplan.solvers import su2
from simplan.state import State, lock_holder
from simplan.study import SCHEMA_VERSION, Study, StudyError, expand

CREATE, RERUN, RETRY, RESUME, UNCHANGED, RUNNING = "create", "rerun", "retry", "resume", "unchanged", "running"
TO_RUN = (CREATE, RERUN, RETRY, RESUME)
SYMBOL = {CREATE: "+", RERUN: "~", RETRY: "!", RESUME: ">", UNCHANGED: "=", RUNNING: "*"}
DONE_MARKER = ".simplan_done.json"


@dataclass
class Case:
    case_id: str
    params: dict
    point_key: str
    fingerprint: str
    components: dict
    config_text: str | None
    mesh: dict | None
    action: str = CREATE
    reason: str = ""
    recovered: dict | None = None  # done-marker found on disk


@dataclass
class Plan:
    study: Study
    cases: list
    orphans: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    executable: Path | None = None

    def count(self, action) -> int:
        return sum(1 for c in self.cases if c.action == action)

    @property
    def to_run(self) -> list:
        return [c for c in self.cases if c.action in TO_RUN]


def point_key(params: dict) -> str:
    return digest(params)[:16]


def _solver_identity(study: Study, cache: BinaryCache):
    container = study.backend.get("container") if study.backend["kind"] == "slurm" else None
    if study.solver["kind"] == "su2" and container:
        # SU2 lives inside the container image: the image's hash identifies the solver.
        img = Path(container["image"])
        if not img.is_file():
            raise StudyError(f"backend.container.image not found: {img}")
        return ({"kind": "su2", "container_sha256": cache.sha(img),
                 "executable": study.solver["executable"]}, study.solver["executable"])
    if study.solver["kind"] == "su2":
        exe = su2.find_executable(study)
        return {"kind": "su2", "binary_sha256": cache.sha(exe)}, exe
    return {"kind": "command", "run": study.solver["run"]}, None


def _mesh_identity(study: Study, params: dict) -> dict | None:
    m = study.mesh
    if m is None:
        return None
    if m.get("file_template"):
        rel = render(m["file_template"], params, "mesh.file")
        path = (study.root / rel).resolve()
        if not path.is_file():
            raise StudyError(f"mesh.file '{rel}' not found (looked in {path})")
        return {"kind": "file", "name": path.name, "path": path, "sha256": None}
    if "file" in m:
        return {"kind": "file", "name": m["file"].name, "path": m["file"], "sha256": None}
    sub = {k: params[k] for k in m["parameters"]}
    cmd = render(m["command"], sub, "mesh.command")
    recipe = {"command": cmd, "output": m["output"],
              "inputs": {p.name: sha256_file(p) for p in m["inputs"]}}
    return {"kind": "command", "name": Path(m["output"]).name, "recipe": recipe,
            "key": digest(recipe)[:16], "command": cmd}


def _explain(old: dict, new: dict) -> str:
    labels = {"solver": "solver binary changed", "template": "template files changed",
              "mesh": "mesh changed", "schema": "simplan schema changed"}
    diffs = []
    for k in sorted(set(old) | set(new)):
        if k == "params" or old.get(k) == new.get(k):
            continue
        if k == "config":
            o, n = old.get(k) or {}, new.get(k) or {}
            diffs += [f"{name} changed" for name in sorted(set(o) | set(n)) if o.get(name) != n.get(name)]
        elif k == "solver" and ("container_sha256" in str(old.get(k)) or "container_sha256" in str(new.get(k))):
            diffs.append("solver container image changed")
        else:
            diffs.append(labels.get(k, k))
    return ", ".join(diffs) or "inputs changed"


def make_plan(study: Study, state: State, holding_lock: bool = False) -> Plan:
    cache = BinaryCache(study.state_dir / "cache.json")
    solver_id, exe = _solver_identity(study, cache)
    points = expand(study)
    plan = Plan(study=study, cases=[], executable=exe)

    cfg_name = study.solver.get("config") if study.solver["kind"] == "su2" else None
    render_names = [cfg_name] if cfg_name else list(study.solver.get("render", []))
    templates = {}
    for rn in render_names:
        p = study.template / rn
        if not p.is_file():
            raise StudyError(f"template file '{rn}' not found in {study.template}")
        templates[rn] = p.read_text(encoding="utf-8")
    other = tree_files(study.template, exclude=set(render_names))
    template_digest = digest(other)

    used = set()
    for t in templates.values():
        used |= placeholders(t)
    if study.mesh and "command" in study.mesh:
        used |= set(study.mesh["parameters"])
    if study.mesh and study.mesh.get("file_template"):
        used |= placeholders(study.mesh["file_template"])
    if study.solver["kind"] == "command":
        used |= placeholders(study.solver["run"])
    unused = [p for p in study.parameters if p not in used]
    if unused:
        plan.warnings.append(f"parameter(s) {', '.join(unused)} are not used by any template file; "
                             "cases will differ only in their labels")

    mesh_sha_cache = {}
    live_lock = None if holding_lock else lock_holder(study.state_dir)
    current_points = set()

    for params in points:
        pk = point_key(params)
        current_points.add(pk)
        mesh = _mesh_identity(study, params)
        if mesh and mesh["kind"] == "file":
            if mesh["path"] not in mesh_sha_cache:
                mesh_sha_cache[mesh["path"]] = sha256_file(mesh["path"])
            mesh["sha256"] = mesh_sha_cache[mesh["path"]]
            mesh_component = {"file": mesh["name"], "sha256": mesh["sha256"]}
        elif mesh:
            mesh_component = {"recipe": mesh["key"]}
        else:
            mesh_component = None

        if cfg_name:
            config_text = su2.render_config(templates[cfg_name], params,
                                            mesh["name"] if mesh else None, cfg_name)
            rendered = {cfg_name: sha256_bytes(config_text.encode())}
        else:
            config_text = None
            rendered = {rn: sha256_bytes(render(t, params, rn).encode()) for rn, t in templates.items()}

        components = {"schema": SCHEMA_VERSION, "solver": solver_id, "config": rendered,
                      "template": template_digest, "mesh": mesh_component, "params": params}
        fp = digest(components)
        case = Case(case_id=fp[:12], params=params, point_key=pk, fingerprint=fp,
                    components=components, config_text=config_text, mesh=mesh)

        rec = state.cases.get(case.case_id)
        marker = study.runs_dir / case.case_id / DONE_MARKER
        if rec and rec.get("status") == "succeeded":
            case.action = UNCHANGED
        elif rec and rec.get("status") == "running" and live_lock is not None:
            case.action, case.reason = RUNNING, "another apply is running it now"
        elif rec and rec.get("status") in ("running", "interrupted") and _marker_ok(marker, fp):
            case.action, case.reason = UNCHANGED, "finished before a crash; recovered from disk"
            case.recovered = json.loads(marker.read_text())
        elif rec and rec.get("status") in ("running", "interrupted"):
            case.action, case.reason = RESUME, "interrupted by a crash or Ctrl-C"
            if rec.get("job_id") and rec.get("backend") == "slurm" and study.backend["kind"] == "slurm":
                case.reason = (f"apply stopped while SLURM job {rec['job_id']} was {rec['status']}; "
                               "will reattach if it is still alive or finished")
        elif rec and rec.get("status") == "failed":
            case.action, case.reason = RETRY, rec.get("error", "failed")
        elif _marker_ok(marker, fp):
            case.action, case.reason = UNCHANGED, "found finished on disk; recovered"
            case.recovered = json.loads(marker.read_text())
        else:
            older = [r for r in state.records_for_point(pk) if r["case_id"] != case.case_id]
            if older:
                case.action = RERUN
                case.reason = _explain(older[-1].get("components", {}), components)
            else:
                case.action = CREATE
        plan.cases.append(case)

    for cid, r in state.cases.items():
        if r.get("point_key") not in current_points and r.get("status") == "succeeded":
            plan.orphans.append(dict(r, case_id=cid))
    return plan


def _marker_ok(marker: Path, fp: str) -> bool:
    try:
        return json.loads(marker.read_text()).get("fingerprint") == fp
    except (OSError, ValueError):
        return False


def fmt_params(params: dict) -> str:
    return "  ".join(f"{k}={v}" for k, v in params.items())


def estimate(plan: Plan, state: State) -> str:
    n = len(plan.to_run)
    if n == 0:
        return ""
    times = [r["runtime_s"] for r in state.cases.values()
             if r.get("status") == "succeeded" and r.get("runtime_s")]
    if not times:
        return "Estimate: none yet (no finished runs to learn from)."
    med = statistics.median(times)
    threads = plan.study.solver["threads"]
    from simplan.runner import fit_to_cores   # same cap apply uses, so the estimate matches the run
    conc = fit_to_cores(plan.study.backend["concurrency"], threads, plan.study.backend["kind"])[0]
    wall = med * -(-n // conc)
    core_h = med * n * threads / 3600
    return (f"Estimate: ~{_dur(wall)} wall at concurrency {conc} "
            f"(median {_dur(med)} per case from {len(times)} earlier runs; ~{core_h:.2f} core-hours).")


def _dur(s: float) -> str:
    if s < 90:
        return f"{s:.0f} s"
    if s < 5400:
        return f"{s / 60:.1f} min"
    return f"{s / 3600:.1f} h"


def render_plan(plan: Plan, state: State) -> str:
    lines = [f"Study: {plan.study.name}  ({len(plan.cases)} cases, "
             f"design {plan.study.design['kind']})", ""]
    for w in plan.warnings:
        lines.append(f"warning: {w}")
    if plan.warnings:
        lines.append("")
    for c in plan.cases:
        label = {CREATE: "create", RERUN: "rerun", RETRY: "retry", RESUME: "resume",
                 UNCHANGED: "done", RUNNING: "running"}[c.action]
        extra = f"   ({c.reason})" if c.reason else ""
        lines.append(f"  {SYMBOL[c.action]} {label:<8} {c.case_id}  {fmt_params(c.params)}{extra}")
    if plan.orphans:
        lines.append("")
        lines.append(f"  {len(plan.orphans)} earlier case(s) are no longer in the study; "
                     "they stay in state and on disk but leave the results table.")
    lines.append("")
    lines.append(f"Plan: {plan.count(CREATE)} to create, {plan.count(RERUN)} to rerun, "
                 f"{plan.count(RETRY)} to retry, {plan.count(RESUME)} to resume, "
                 f"{plan.count(UNCHANGED)} unchanged.")
    est = estimate(plan, state)
    if est:
        lines.append(est)
    if not plan.to_run:
        lines.append("Nothing to run. Results are up to date.")
    return "\n".join(lines)
