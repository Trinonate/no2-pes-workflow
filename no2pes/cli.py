from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

from . import collect as collect_mod
from . import config, report, scheduler, template

ROOT = Path(__file__).resolve().parents[1]


def _resolve(value):
    path = Path(value)
    if path.is_absolute():
        return path
    return (ROOT / path).resolve()


def _stage_parser(parser):
    parser.add_argument("stage", choices=["stage1", "stage2"])
    parser.add_argument("--cores", type=int, default=None)
    parser.add_argument("--poll", type=int, default=None)
    parser.add_argument("--points", default=None)


def check(_args):
    project = config.load_project(ROOT)
    problems = []
    print(f"project root: {ROOT}")
    print(f"python: {sys.version.split()[0]}")
    try:
        import yaml  # noqa: F401
        print("pyyaml: ok")
    except Exception as exc:
        problems.append(f"pyyaml unavailable: {exc}")
    for name in ("molpro", "bsub", "bjobs", "bkill"):
        path = shutil.which(name)
        if path:
            print(f"{name}: {path}")
        else:
            problems.append(f"{name} not found in PATH")
    template_path = Path(project["template"])
    if not template_path.is_file():
        problems.append(f"template not found: {template_path}")
    else:
        try:
            template.render_template_text(
                template_path.read_text(encoding="utf-8"), 2.2, 0.5, 90.0
            )
            print(f"template: ok ({template_path})")
        except Exception as exc:
            problems.append(f"template check failed: {exc}")
    for name in ("config/lines.yaml", "config/project.yaml"):
        path = ROOT / name
        if path.is_file():
            print(f"{name}: ok")
        else:
            problems.append(f"{name} not found")
    for key in ("runs_dir", "data_dir", "state_dir", "logs_dir"):
        path = Path(project[key])
        try:
            path.mkdir(parents=True, exist_ok=True)
            print(f"{key}: writable ({path})")
        except OSError as exc:
            problems.append(f"{key} is not writable ({path}): {exc}")
    if problems:
        print("\nPROBLEMS:")
        for problem in problems:
            print(f"  - {problem}")
        return 1
    print("\ncheck: ok")
    return 0


def plan(args):
    return scheduler.plan_stage(
        ROOT, args.stage, cores=args.cores, grid_path=args.points
    )


def _background_command(args, command_name):
    command = [
        sys.executable,
        "-m",
        "no2pes.cli",
        command_name,
        args.stage,
        "--foreground",
    ]
    if getattr(args, "cores", None) is not None:
        command.extend(["--cores", str(args.cores)])
    if getattr(args, "poll", None) is not None:
        command.extend(["--poll", str(args.poll)])
    if getattr(args, "points", None):
        command.extend(["--points", args.points])
    if getattr(args, "max_cycles", None) is not None:
        command.extend(["--max-cycles", str(args.max_cycles)])
    return command


def _launch_background(args, command_name):
    log_dir = ROOT / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S")
    out_path = log_dir / f"{command_name}_{args.stage}_{stamp}.out"
    err_path = log_dir / f"{command_name}_{args.stage}_{stamp}.err"
    command = _background_command(args, command_name)
    with out_path.open("wb") as stdout, err_path.open("wb") as stderr:
        process = subprocess.Popen(
            command,
            cwd=str(ROOT),
            stdout=stdout,
            stderr=stderr,
            start_new_session=True,
        )
    time.sleep(0.3)
    print(f"已转入后台运行: stage={args.stage} PID={process.pid}", flush=True)
    print(f"标准输出: {out_path.relative_to(ROOT)}", flush=True)
    print(f"错误输出: {err_path.relative_to(ROOT)}", flush=True)
    print("查看状态: ./pesctl status", flush=True)
    code = process.poll()
    if code is not None:
        print(f"后台进程已退出，exit={code}；请查看 {err_path}", file=sys.stderr)
        return code
    return 0


def generate(args):
    return scheduler.generate_stage(ROOT, args.stage, grid_path=args.points)


def submit(args):
    if not args.foreground:
        return _launch_background(args, "submit")
    scheduler.verify_generated(ROOT, args.stage, args.points)
    return scheduler.run_stage(
        ROOT,
        args.stage,
        cores=args.cores,
        poll=args.poll,
        grid_path=args.points,
        max_cycles=getattr(args, "max_cycles", None),
    )


def run(args):
    if not args.foreground:
        return _launch_background(args, "run")
    scheduler.generate_stage(ROOT, args.stage, grid_path=args.points)
    return scheduler.run_stage(
        ROOT,
        args.stage,
        cores=args.cores,
        poll=args.poll,
        grid_path=args.points,
        max_cycles=args.max_cycles,
    )


def status(args):
    return scheduler.status(ROOT, stage=args.stage)


def stop(args):
    return scheduler.stop(ROOT, now=args.now, stage=args.stage)


def clear(args):
    return scheduler.clear_schedule(ROOT, stage=args.stage)


def retry(args):
    return scheduler.retry_stage2(
        ROOT,
        points_path=args.file,
        max_jobs=args.max_jobs,
        submit=not args.no_submit,
        dry_run=args.dry_run,
    )


def reset(args):
    return scheduler.reset(ROOT, args.target)


def timing(_args):
    project = config.load_project(ROOT)
    data_dir = Path(project["data_dir"])
    timing_path = data_dir / "timing.csv"
    status_path = data_dir / "status.csv"
    timing_count = report.write_timing_csv(Path(project["runs_dir"]), timing_path)
    status_count = report.write_status_csv(Path(project["runs_dir"]), status_path)
    summary = report.summarize(Path(project["runs_dir"]))
    print(f"timing rows: {timing_count} -> {timing_path}")
    print(f"status rows: {status_count} -> {status_path}")
    print(f"active tasks: {summary['active_tasks']}")
    print(f"by status: {summary['by_status']}")
    print(f"by stage: {summary['by_stage']}")
    print(f"total wall seconds: {summary['total_wall_seconds']:.1f}")
    if summary["failed_pids"]:
        print("failed: " + ", ".join(str(pid) for pid in summary["failed_pids"][:20]))
    return 0


def collect(args):
    project = config.load_project(ROOT)
    runs_dir = _resolve(args.runs or project["runs_dir"])
    default_name = "pes_energies.csv" if args.format == "csv" else "pes_energies.dat"
    out_path = _resolve(args.out or str(Path(project["data_dir"]) / default_name))
    report_path = _resolve(
        args.report or str(Path(project["data_dir"]) / "collect_report.txt")
    )
    manifest_path = _resolve(
        args.points_manifest
        or str(Path(project["data_dir"]) / "calculated_points.csv")
    )
    stages = [item.strip() for item in str(args.stages).split(",") if item.strip()] or ["all"]
    preserve_state_order = args.preserve_state_order or args.format == "csv"
    rows, issues = collect_mod.collect_rows(
        runs_dir=runs_dir,
        stages=stages,
        n_ap=args.n_ap,
        n_app=args.n_app,
        preserve_state_order=preserve_state_order,
        fill_nan=args.fill_nan,
        include_inactive=args.include_inactive,
    )
    rows = collect_mod.deduplicate(rows, args.dedup, issues)
    if args.mirror_theta:
        rows = collect_mod.mirror_theta(rows, issues)
    rows = collect_mod.sort_rows(rows, args.sort)
    header = args.header or args.format == "csv"
    text = collect_mod.render_output(rows, args.format, args.unit, header=header)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(text, encoding="utf-8")
    manifest_count = collect_mod.write_points_manifest(runs_dir, manifest_path)
    summary = [
        f"runs: {runs_dir}",
        f"stages: {','.join(stages)}",
        f"format: {args.format}",
        f"rows written: {len(rows)}",
        f"output: {out_path}",
        f"calculated points manifest: {manifest_path} ({manifest_count} rows)",
        f"unit: {args.unit}",
        f"sort: {args.sort}",
        f"preserve_state_order: {preserve_state_order}",
        f"mirror_theta: {args.mirror_theta}",
        f"dedup: {args.dedup}",
        f"include_inactive: {args.include_inactive}",
        "",
    ]
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text("\n".join(summary + issues) + "\n", encoding="utf-8")
    print(f"wrote {len(rows)} rows to {out_path}")
    print(f"manifest: {manifest_path} ({manifest_count} rows)")
    print(f"report: {report_path}")
    return 0


def parse_args(argv=None):
    parser = argparse.ArgumentParser(prog="pesctl")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("check", help="check python, molpro, LSF and config")
    p.set_defaults(func=check)

    p = sub.add_parser("generate", help="create task directories and inputs")
    p.add_argument("stage", choices=["stage1", "stage2"])
    p.add_argument("--points", default=None, help="stage2 point CSV override")
    p.set_defaults(func=generate)

    p = sub.add_parser("submit", help="submit an already-generated stage")
    _stage_parser(p)
    p.add_argument("--foreground", action="store_true")
    p.set_defaults(func=submit)

    p = sub.add_parser("plan", help="show task counts and preview")
    _stage_parser(p)
    p.set_defaults(func=plan)

    p = sub.add_parser("run", help="generate and run a stage")
    _stage_parser(p)
    p.add_argument("--max-cycles", type=int, default=None, help=argparse.SUPPRESS)
    p.add_argument("--foreground", action="store_true")
    p.set_defaults(func=run)

    p = sub.add_parser("status", help="show progress for all or one stage")
    p.add_argument("stage", nargs="?", choices=["stage1", "stage2"])
    p.set_defaults(func=status)

    p = sub.add_parser("stop", help="request a graceful stop")
    p.add_argument("stage", nargs="?", choices=["stage1", "stage2"])
    p.add_argument("--now", action="store_true")
    p.set_defaults(func=stop)

    p = sub.add_parser("clear", help="clear schedule logs/state without deleting results")
    p.add_argument("stage", nargs="?", choices=["stage1", "stage2"])
    p.set_defaults(func=clear)

    p = sub.add_parser("reset", help="archive one task and mark it pending")
    p.add_argument("target")
    p.set_defaults(func=reset)

    p = sub.add_parser("retry", help="reset bad stage2 points and resubmit them")
    p.add_argument("stage", choices=["stage2"])
    p.add_argument("--file", default=None)
    p.add_argument("--max-jobs", type=int, default=None)
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--no-submit", action="store_true")
    p.set_defaults(func=retry)

    p = sub.add_parser("report", help="write timing.csv and status.csv")
    p.set_defaults(func=timing)

    p = sub.add_parser("collect", help="collect energies into text or CSV")
    p.add_argument("--runs", default=None)
    p.add_argument("--out", default=None)
    p.add_argument("--report", default=None)
    p.add_argument("--format", choices=["text", "csv"], default="text")
    p.add_argument("--points-manifest", default=None)
    p.add_argument("--stages", default="all")
    p.add_argument("--n-ap", type=int, default=None)
    p.add_argument("--n-app", type=int, default=None)
    p.add_argument("--unit", choices=["hartree", "ev"], default="hartree")
    p.add_argument("--sort", choices=["r,R,theta", "theta,R,r", "none"], default="r,R,theta")
    p.add_argument("--preserve-state-order", action="store_true")
    p.add_argument("--mirror-theta", action="store_true")
    p.add_argument("--header", action="store_true")
    p.add_argument("--fill-nan", action="store_true")
    p.add_argument("--dedup", choices=["stage", "first", "last", "none"], default="stage")
    p.add_argument("--include-inactive", action="store_true")
    p.set_defaults(func=collect)
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    try:
        return args.func(args)
    except (ValueError, FileNotFoundError, RuntimeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
