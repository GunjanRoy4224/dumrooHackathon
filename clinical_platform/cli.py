"""Command-line interface for the Mini Clinical Data Platform."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import polars as pl

from .bad_inputs import run_bad_input_tests
from .config import PipelineConfig
from .data_generator import generate_synthetic_cohort
from .pipeline import run_pipeline


def _cmd_profile(input_dir: Path) -> None:
    """Quickly profile all four CSVs before running normalization."""
    for name in ("patients.csv", "conditions.csv", "medications.csv", "observations.csv"):
        p = input_dir / name
        if not p.exists():
            print(f"[MISSING] {p}")
            continue
        df = pl.read_csv(p, infer_schema=False, null_values=[])
        print(f"\n=== {name} ({df.height:,} rows, {len(df.columns)} cols) ===")
        print("Columns:", ", ".join(df.columns))
        dups = df.is_duplicated().sum()
        print(f"Exact duplicate rows: {dups:,}")
        for col in ("BIRTHDATE", "DEATHDATE", "START", "STOP", "DATE", "ENCOUNTER", "UNITS", "VALUE", "REASONCODE"):
            if col in df.columns:
                blanks = (df[col].str.strip_chars() == "").sum()
                sample = [v for v in df[col].head(3).to_list() if v]
                print(f"  {col}: blanks={blanks:,} | sample={sample}")
        if name == "observations.csv" and "CODE" in df.columns:
            hba1c = df.filter(pl.col("CODE") == "4548-4")
            units = hba1c.group_by("UNITS").len().sort("len", descending=True) if "UNITS" in hba1c.columns else None
            print(f"  HbA1c (4548-4) rows: {hba1c.height:,}")
            if units is not None:
                print(f"  HbA1c units: {units.to_dicts()}")
        if name == "medications.csv" and "DESCRIPTION" in df.columns:
            met = df.filter(pl.col("DESCRIPTION").str.to_lowercase().str.contains("metformin"))
            print(f"  Metformin-like rows: {met.height:,}")
            if met.height > 0:
                print("  Distinct metformin forms:")
                for row in met.select(["CODE", "DESCRIPTION"]).unique().head(10).iter_rows():
                    print(f"    {row[0]}: {row[1]}")
        if name == "conditions.csv" and "CODE" in df.columns:
            t2d = df.filter(pl.col("CODE") == "44054006")
            print(f"  Diabetes (44054006) rows: {t2d.height:,}, labels={t2d['DESCRIPTION'].unique().to_list()}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Mini Clinical Data Platform CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_prof = sub.add_parser("profile", help="Inspect raw CSV schemas, blanks, duplicates, and code quirks")
    p_prof.add_argument("--input", type=Path, required=True, help="Folder containing the 4 raw CSV files")

    p_run = sub.add_parser("run", help="Run the complete ETL, privacy, date-shift, and leak-scan pipeline")
    p_run.add_argument("--input", type=Path, required=True, help="Folder containing the 4 raw CSV files")
    p_run.add_argument("--out", type=Path, default=Path("output"), help="Output directory for clean store & reports")
    p_run.add_argument("--salt-file", type=Path, default=None, help="Optional local salt file for cross-folder stable IDs (never commit!)")
    p_run.add_argument("--no-date-shift", action="store_true", help="Disable per-patient date shifting")

    p_bad = sub.add_parser("bad-inputs", help="Run adversarial bad-input & privacy suppression test suite")
    p_bad.add_argument("--json", action="store_true", help="Output JSON format")

    p_gen = sub.add_parser("generate-test-data", help="Generate a synthetic 4-CSV folder with edge cases")
    p_gen.add_argument("--out", type=Path, default=Path("synthetic_data"), help="Target directory")

    p_srv = sub.add_parser("serve", help="Start FastAPI privacy-preserving aggregate query API")
    p_srv.add_argument("--db", type=Path, default=Path("output/clinical_clean.db"))
    p_srv.add_argument("--port", type=int, default=8000)

    args = parser.parse_args()

    if args.command == "profile":
        _cmd_profile(args.input)
    elif args.command == "run":
        cfg = PipelineConfig(
            input_dir=args.input,
            output_dir=args.out,
            salt_file=args.salt_file,
            enable_date_shift=not args.no_date_shift,
        )
        report = run_pipeline(cfg)
        print(json.dumps(report, indent=2))
        if not report["phi_leak_scan"]["passed"]:
            raise SystemExit("ERROR: PHI leak scan failed! Check pipeline_report.json.")
    elif args.command == "bad-inputs":
        results = run_bad_input_tests()
        if args.json:
            print(json.dumps(results, indent=2))
        else:
            for r in results:
                status = "PASS" if r["passed"] else "FAIL"
                print(f"[{status}] {r['test_id']}: {r['attack']}")
                print(f"       Expected: {r['expected']}")
                print(f"       Actual:   {r['actual']}")
        if not all(r["passed"] for r in results):
            raise SystemExit(1)
    elif args.command == "generate-test-data":
        meta = generate_synthetic_cohort(args.out)
        print(f"Generated synthetic clinical folder at {args.out}: {meta}")
    elif args.command == "serve":
        import os
        import uvicorn

        os.environ["CLINICAL_DB_PATH"] = str(args.db.resolve())
        uvicorn.run(
            "clinical_platform.api:app",
            host="127.0.0.1",
            port=args.port,
            reload=False,
            access_log=False,
            h11_max_incomplete_event_size=8192,
            timeout_keep_alive=5,
        )


if __name__ == "__main__":
    main()
