"""Adversarial bad-input test suite (creates isolated temp copies, never mutates raw data).

Tests at least 5 bad-input failure modes:
1. Incompatible HbA1c unit (`mg/dL` instead of `%` or convertible `mmol/mol`).
2. Impossible calendar date (`2021-02-30`) and out-of-range future date (`2099-01-01`).
3. Record referencing an unknown/orphan patient UUID.
4. Exact duplicate clinical records.
5. Singling-out aggregate query targeting < 10 patients (must be refused!).
"""

from __future__ import annotations

import csv
import tempfile
from pathlib import Path
from typing import Any

from .config import PipelineConfig
from .data_generator import generate_synthetic_cohort
from .pipeline import run_pipeline
from .queries import ClinicalQueryEngine, SmallCellSuppressedError


def run_bad_input_tests(source_dir: Path | None = None) -> list[dict[str, Any]]:
    """Run adversarial bad-input tests and return structured pass/fail evidence."""
    with tempfile.TemporaryDirectory(prefix="clinical_bad_inputs_") as tmp:
        tmp_path = Path(tmp)
        work_in = tmp_path / "input"
        work_out = tmp_path / "output"

        # Use a clean synthetic baseline so tests stay fast (<1s) and never touch real 340 MB data
        generate_synthetic_cohort(work_in, n_qualifying=12, n_non_qualifying=8, include_edge_cases=False)

        # Inject explicit bad inputs
        obs_path = work_in / "observations.csv"
        with obs_path.open("a", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            # Test 1: Wrong unit on HbA1c
            w.writerow(["2022-01-15T10:00:00Z", "00000000-0000-4000-8000-000000000001", "", "4548-4", "HbA1c", "185", "mg/dL", "numeric"])
            # Test 2a: Impossible Gregorian date
            w.writerow(["2021-02-30T10:00:00Z", "00000000-0000-4000-8000-000000000001", "", "4548-4", "HbA1c", "7.0", "%", "numeric"])
            # Test 2b: Future out-of-range year
            w.writerow(["2099-05-01T10:00:00Z", "00000000-0000-4000-8000-000000000001", "", "4548-4", "HbA1c", "7.1", "%", "numeric"])
            # Test 3: Orphan/unknown patient UUID
            w.writerow(["2022-02-01T10:00:00Z", "ffffffff-ffff-4000-8000-000000000999", "", "4548-4", "HbA1c", "8.4", "%", "numeric"])
            # Test 4: Exact duplicate observation
            w.writerow(["2020-05-11T00:15:00Z", "00000000-0000-4000-8000-000000000001", "11111111-1111-4000-8000-000000000001", "4548-4", "Hemoglobin A1c/Hemoglobin.total in Blood", "6.8", "%", "numeric"])

        report = run_pipeline(PipelineConfig(input_dir=work_in, output_dir=work_out, enable_date_shift=True))
        obs_rules = report["rule_impact"]["observations.csv"]

        # Test 5: Singling-out query on rare condition (< 10 patients -> 1 patient)
        engine = ClinicalQueryEngine(work_out / "clinical_clean.db")
        suppressed = False
        query_response = ""
        try:
            engine.count_by_diagnosis("99999901")
            query_response = "ERROR: Query was NOT suppressed!"
        except SmallCellSuppressedError as exc:
            suppressed = True
            query_response = str(exc)

        # Verify clean answer stayed exactly 12 (none of the bad rows corrupted it!)
        answer_ok = report["research_question_answer"] == 12
        leak_ok = report["phi_leak_scan"]["passed"]

        return [
            {
                "test_id": "BAD-1",
                "attack": "HbA1c lab result in wrong unit (185 mg/dL)",
                "expected": "Quarantined under incompatible_unit; excluded from clean table",
                "actual": f"Quarantined count = {obs_rules.get('incompatible_unit', 0)}",
                "passed": obs_rules.get("incompatible_unit", 0) == 1 and answer_ok,
            },
            {
                "test_id": "BAD-2",
                "attack": "Impossible date (2021-02-30) & future year (2099-05-01)",
                "expected": "Both quarantined (impossible_date, out_of_range_year)",
                "actual": (
                    f"impossible_date={obs_rules.get('impossible_date', 0)}, "
                    f"out_of_range_year={obs_rules.get('out_of_range_year', 0)}"
                ),
                "passed": (
                    obs_rules.get("impossible_date", 0) == 1
                    and obs_rules.get("out_of_range_year", 0) == 1
                    and answer_ok
                ),
            },
            {
                "test_id": "BAD-3",
                "attack": "Observation for unknown/orphan patient UUID",
                "expected": "Quarantined under unknown_patient; raw UUID redacted from logs",
                "actual": (
                    f"unknown_patient={obs_rules.get('unknown_patient', 0)}, "
                    f"phi_leak_scan_passed={leak_ok}"
                ),
                "passed": obs_rules.get("unknown_patient", 0) == 1 and leak_ok,
            },
            {
                "test_id": "BAD-4",
                "attack": "Exact duplicate HbA1c observation row",
                "expected": "Removed & logged in quarantine_log (exact_duplicate_row)",
                "actual": f"exact_duplicate_row={obs_rules.get('exact_duplicate_row', 0)}",
                "passed": obs_rules.get("exact_duplicate_row", 0) == 1 and answer_ok,
            },
            {
                "test_id": "BAD-5",
                "attack": "Singling-out query targeting rare condition (n = 1 < 10)",
                "expected": "Query API refuses with HTTP 403 / SmallCellSuppressedError",
                "actual": query_response,
                "passed": suppressed,
            },
            {
                "test_id": "BONUS-1",
                "attack": "Date-shift invariance check across all 4 files",
                "expected": "Shifted research answer equals unshifted answer (12 == 12)",
                "actual": (
                    f"unshifted={report['cohort_funnel_unshifted']['hba1c_gt_5_7_after_first_met']}, "
                    f"shifted={report['cohort_funnel_final']['hba1c_gt_5_7_after_first_met']}"
                ),
                "passed": report["date_shift_invariance_verified"] and answer_ok,
            },
        ]
