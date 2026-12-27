"""Final submission verification script for the real Coherent clean store."""

from __future__ import annotations

import pathlib
import sqlite3
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from clinical_platform.queries import ClinicalQueryEngine, SmallCellSuppressedError


def main() -> None:
    db = ROOT / "output" / "clinical_clean.db"
    if not db.exists():
        raise SystemExit(f"Missing database: {db}")

    engine = ClinicalQueryEngine(db)
    rq = engine.get_research_question()
    print("=== SQLITE RESEARCH QUESTION (Polars <-> SQL Parity) ===")
    print(f"Answer: {rq['patient_count']}")
    assert rq["patient_count"] == 66, f"Expected 66, got {rq['patient_count']}"

    print("\n=== COHORT FUNNEL ===")
    for step in engine.get_cohort_funnel():
        print(f"  {step['step_order']}. {step['step_name']}: {step['patient_count']}")

    print("\n=== QUARANTINE SUMMARY ===")
    for row in engine.quarantine_summary():
        print(f"  {row['source_file']} | {row['rule_code']} | {row['reason']}: {row['rejected_rows']:,}")

    print("\n=== TOP 5 CONDITIONS & TOP 5 GENERIC DRUGS (n >= 10) ===")
    print("Conditions:", engine.top_conditions(5))
    print("Drugs:", engine.top_drugs(5))

    conn = sqlite3.connect(str(db))
    try:
        print("\n=== SPOT-CHECK NORMALIZED TRICKY MEDICATIONS ===")
        rows = conn.execute(
            """
            SELECT DISTINCT code, generic_name
            FROM medications
            WHERE code IN ('860975','1870230','789980','313002','834357','1946840','896209','748856','1000126')
            ORDER BY code;
            """
        ).fetchall()
        for r in rows:
            print(f"  {r[0]} -> {r[1]}")

        print("\n=== REAL RARE CONDITION SUPPRESSION (< 10) ===")
        rare = conn.execute(
            "SELECT code, COUNT(DISTINCT patient_id) AS n FROM conditions "
            "GROUP BY code HAVING n BETWEEN 1 AND 9 ORDER BY n ASC LIMIT 1;"
        ).fetchone()
        if rare:
            try:
                engine.count_by_diagnosis(rare[0])
                raise AssertionError("FAIL: rare condition was NOT suppressed!")
            except SmallCellSuppressedError as exc:
                print(f"  [PASS] Rare SNOMED {rare[0]} (n={rare[1]}) blocked: {exc}")

        print("\n=== SCHEMA & PHI SPOT-CHECK ===")
        print("  patients cols:", [r[1] for r in conn.execute("PRAGMA table_info(patients);").fetchall()])
        print("  sample patient:", conn.execute("SELECT * FROM patients LIMIT 1;").fetchone())
        print("  sample quarantine:", conn.execute("SELECT * FROM quarantine_log LIMIT 3;").fetchall())
    finally:
        conn.close()

    # Check live-call SQL template executes cleanly
    sql_templates = (ROOT / "clinical_platform" / "sql" / "03_live_call_templates.sql").read_text(encoding="utf-8")
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        stmts = [s.strip() for s in sql_templates.split(";") if s.strip() and not s.strip().startswith("--") or "SELECT" in s.upper()]
        ok_count = 0
        for s in stmts:
            if "SELECT" in s.upper():
                res = conn.execute(s).fetchall()
                ok_count += 1
        print(f"\n[PASS] Executed {ok_count} live-call SQL templates cleanly.")
    finally:
        conn.close()

    print("\nALL SUBMISSION VERIFICATION CHECKS PASSED.")


if __name__ == "__main__":
    main()
