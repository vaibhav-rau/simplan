"""Command line: simplan init | plan | apply | show."""

from __future__ import annotations

import argparse
import shutil
import sys
from importlib import resources
from pathlib import Path

from simplan import __version__
from simplan.planner import make_plan, render_plan
from simplan.results import rows_for, table, to_csv, to_json
from simplan.state import LockError, State
from simplan.study import StudyError, expand, load_study

BLANK_STUDY = """\
name: my-study
template: case            # folder copied into every case; {{ name }} placeholders get filled
solver:
  kind: su2
  executable: SU2_CFD     # or a full path; or set SIMPLAN_SU2_CFD
  config: case.cfg        # the SU2 config inside the template folder
  threads: 1
mesh:
  file: grids/mesh.su2    # simplan sets MESH_FILENAME for you
parameters:
  aoa: [0, 5, 10]
design: full_factorial    # or: {latin_hypercube: {samples: 20, seed: 0}}
outputs:
  - {name: CL, column: CL}
  - {name: CD, column: CD}
  - {name: rms_rho, column: "rms[Rho]"}
backend:
  kind: local
  concurrency: 1
"""


def _find(args) -> Path:
    return Path(args.file) if args.file else Path.cwd() / "study.yaml"


def cmd_init(args) -> int:
    dest = Path(args.dir).resolve()
    if (dest / "study.yaml").exists():
        print(f"{dest / 'study.yaml'} already exists; not touching it.")
        return 1
    dest.mkdir(parents=True, exist_ok=True)
    if args.blank:
        (dest / "case").mkdir(exist_ok=True)
        (dest / "grids").mkdir(exist_ok=True)
        (dest / "study.yaml").write_text(BLANK_STUDY)
        (dest / "case" / "case.cfg").write_text("% Put your SU2 config here. Use {{ aoa }} where a parameter goes.\n"
                                                "AOA= {{ aoa }}\n")
        print(f"Wrote a blank study in {dest}. Add your SU2 config to case/case.cfg and a mesh to grids/.")
        return 0
    src = resources.files("simplan") / "templates" / "naca0012"
    with resources.as_file(src) as s:
        for p in Path(s).rglob("*"):
            rel = p.relative_to(s)
            if "__pycache__" in rel.parts:
                continue
            if p.is_dir():
                (dest / rel).mkdir(parents=True, exist_ok=True)
            else:
                (dest / rel).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(p, dest / rel)
    print(f"Wrote the NACA 0012 example study to {dest}.\nNext: cd {args.dir} && simplan plan")
    return 0


def cmd_plan(args) -> int:
    study = load_study(_find(args))
    state = State(study.state_dir, study.name)
    plan = make_plan(study, state)
    print(render_plan(plan, state))
    if args.detailed_exitcode and plan.to_run:
        return 2
    return 0


def cmd_apply(args) -> int:
    from simplan.runner import apply
    study = load_study(_find(args))
    return apply(study, assume_yes=args.yes, concurrency=args.concurrency)


def cmd_show(args) -> int:
    study = load_study(_find(args))
    state = State(study.state_dir, study.name)
    if args.all:
        items = [(cid, r["params"]) for cid, r in state.cases.items()]
    else:
        from simplan.planner import point_key
        items = []
        for params in expand(study):
            recs = state.records_for_point(point_key(params))
            done = [r for r in recs if r.get("status") == "succeeded"]
            pick = (done or recs or [None])[-1]
            items.append((pick["case_id"] if pick else None, params))
    cols, rows = rows_for(study, state, items)
    if args.format == "csv":
        sys.stdout.write(to_csv(cols, rows))
    elif args.format == "json":
        print(to_json(cols, rows))
    else:
        print(f"Study: {study.name}   state serial {state.serial}   ({len(rows)} cases)\n")
        print(table(cols, rows))
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="simplan", description="Plan and run simulation studies, reproducibly.")
    ap.add_argument("--version", action="version", version=f"simplan {__version__}")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("init", help="create a study (the NACA 0012 example by default)")
    p.add_argument("dir", nargs="?", default=".")
    p.add_argument("--blank", action="store_true", help="write an empty skeleton instead of the example")
    p.set_defaults(fn=cmd_init)

    for name, fn, helptext in (("plan", cmd_plan, "show what apply would run, and why"),
                               ("apply", cmd_apply, "run the cases the plan marks"),
                               ("show", cmd_show, "show recorded results")):
        p = sub.add_parser(name, help=helptext)
        p.add_argument("-f", "--file", help="study file (default: ./study.yaml)")
        p.set_defaults(fn=fn)
        if name == "plan":
            p.add_argument("--detailed-exitcode", action="store_true",
                           help="exit 2 when there is work to do (for CI)")
        if name == "apply":
            p.add_argument("-y", "--yes", action="store_true", help="don't ask for confirmation")
            p.add_argument("-j", "--concurrency", type=int, help="override backend.concurrency")
        if name == "show":
            p.add_argument("--format", choices=["table", "csv", "json"], default="table")
            p.add_argument("--all", action="store_true", help="every case in state, not just this study's")

    args = ap.parse_args(argv)
    try:
        return args.fn(args)
    except (StudyError, LockError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
