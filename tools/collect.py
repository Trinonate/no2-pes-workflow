#!/usr/bin/env python3
import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from no2pes.config import load_project
from no2pes.collect import (
    collect_rows,
    deduplicate,
    mirror_theta,
    render_output,
    sort_rows,
    write_points_manifest,
)

PROJECT = load_project(ROOT)


def parse_args():
    parser = argparse.ArgumentParser()
    parser.add_argument("--runs", default=PROJECT["runs_dir"])
    parser.add_argument("--out", default=None)
    parser.add_argument(
        "--report",
        default=str(Path(PROJECT["data_dir"]) / "collect_report.txt"),
    )
    parser.add_argument("--format", choices=["text", "csv"], default="text")
    parser.add_argument(
        "--points-manifest",
        default=str(
            Path(PROJECT["data_dir"]) / "calculated_points.csv"
        ),
    )
    parser.add_argument("--stages", default="all")
    parser.add_argument(
        "--n-ap", type=int, default=None, help="omit to auto-detect"
    )
    parser.add_argument(
        "--n-app", type=int, default=None, help="omit to auto-detect"
    )
    parser.add_argument("--unit", choices=["hartree", "ev"], default="hartree")
    parser.add_argument(
        "--sort", choices=["r,R,theta", "theta,R,r", "none"], default="r,R,theta"
    )
    parser.add_argument("--preserve-state-order", action="store_true")
    parser.add_argument("--mirror-theta", action="store_true")
    parser.add_argument("--header", action="store_true")
    parser.add_argument("--fill-nan", action="store_true")
    parser.add_argument(
        "--dedup", choices=["stage", "first", "last", "none"], default="stage"
    )
    parser.add_argument("--include-inactive", action="store_true")
    return parser.parse_args()


def resolve(value):
    path = Path(value)
    if path.is_absolute():
        return path
    return (ROOT / path).resolve()


def parse_stages(value):
    items = [item.strip() for item in value.split(",") if item.strip()]
    return items or ["all"]


def main():
    args = parse_args()
    runs_dir = resolve(args.runs)
    default_name = (
        "pes_energies.csv" if args.format == "csv" else "pes_energies.dat"
    )
    out_path = resolve(
        args.out or str(Path(PROJECT["data_dir"]) / default_name)
    )
    report_path = resolve(args.report)
    manifest_path = resolve(args.points_manifest)
    stages = parse_stages(args.stages)

    preserve_state_order = args.preserve_state_order or args.format == "csv"
    rows, report = collect_rows(
        runs_dir=runs_dir,
        stages=stages,
        n_ap=args.n_ap,
        n_app=args.n_app,
        preserve_state_order=preserve_state_order,
        fill_nan=args.fill_nan,
        include_inactive=args.include_inactive,
    )
    rows = deduplicate(rows, args.dedup, report)
    if args.mirror_theta:
        rows = mirror_theta(rows, report)
    rows = sort_rows(rows, args.sort)

    header = args.header or args.format == "csv"
    text = render_output(rows, args.format, args.unit, header=header)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(text, encoding="utf-8")
    manifest_count = write_points_manifest(runs_dir, manifest_path)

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
    report_text = "\n".join(summary + report) + "\n"
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(report_text, encoding="utf-8")

    print(f"wrote {len(rows)} rows to {out_path}")
    print(f"manifest: {manifest_path} ({manifest_count} rows)")
    print(f"report: {report_path}")
    if report:
        print(f"report has {len(report)} entries")


if __name__ == "__main__":
    main()
