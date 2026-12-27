"""Synthetic dataset generator matching the exact 4-CSV Coherent/Synthea schema.

Used for:
1. Cold-run hidden-folder reusability verification (proving zero hardcoded IDs/answers).
2. Automated pytest verification of edge cases (exact birthday 18, > vs >= day,
   timestamp-to-calendar-date without UTC shift, IFCC mmol/mol conversion, blank STOP,
   exact duplicate removal, orphan patient rejection, and small-cell suppression).
"""

from __future__ import annotations

import csv
from pathlib import Path

PATIENTS_HEADER = [
    "Id", "BIRTHDATE", "DEATHDATE", "SSN", "DRIVERS", "PASSPORT", "PREFIX",
    "FIRST", "LAST", "SUFFIX", "MAIDEN", "MARITAL", "RACE", "ETHNICITY",
    "GENDER", "BIRTHPLACE", "ADDRESS", "CITY", "STATE", "COUNTY", "ZIP",
    "LAT", "LON", "HEALTHCARE_EXPENSES", "HEALTHCARE_COVERAGE",
]
CONDITIONS_HEADER = ["START", "STOP", "PATIENT", "ENCOUNTER", "CODE", "DESCRIPTION"]
MEDICATIONS_HEADER = [
    "START", "STOP", "PATIENT", "PAYER", "ENCOUNTER", "CODE", "DESCRIPTION",
    "BASE_COST", "PAYER_COVERAGE", "DISPENSES", "TOTALCOST", "REASONCODE", "REASONDESCRIPTION",
]
OBSERVATIONS_HEADER = ["DATE", "PATIENT", "ENCOUNTER", "CODE", "DESCRIPTION", "VALUE", "UNITS", "TYPE"]


def _write_csv(path: Path, header: list[str], rows: list[list[str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)


def generate_synthetic_cohort(
    output_dir: Path,
    n_qualifying: int = 12,
    n_non_qualifying: int = 8,
    include_edge_cases: bool = True,
) -> dict[str, int]:
    """Generate a deterministic synthetic 4-CSV clinical folder.

    Returns ground-truth counts including the expected research-question answer.
    """
    patients: list[list[str]] = []
    conditions: list[list[str]] = []
    medications: list[list[str]] = []
    observations: list[list[str]] = []

    def _pid(i: int) -> str:
        return f"00000000-0000-4000-8000-{i:012d}"

    def _enc(i: int) -> str:
        return f"11111111-1111-4000-8000-{i:012d}"

    idx = 1
    # 1. Qualifying adult T2D + metformin + HbA1c > 5.7% on strictly later calendar day
    for k in range(n_qualifying):
        pid = _pid(idx)
        # Put one patient right on their 18th birthday with a late-night timestamp!
        birth = "2002-05-10" if k == 0 else "1975-03-15"
        met_start = "2020-05-10T23:30:00Z" if k == 0 else "2020-06-01T09:15:00Z"
        obs_date = "2020-05-11T00:15:00Z" if k == 0 else "2020-09-01T14:00:00Z"
        # Include one valid IFCC mmol/mol HbA1c (48 mmol/mol -> 6.54% > 5.7%)!
        if k == 1 and include_edge_cases:
            hba1c_val, hba1c_unit = "48", "mmol/mol"
        else:
            hba1c_val, hba1c_unit = "6.8", "%"

        patients.append([
            pid, birth, "", f"999-00-{idx:04d}", f"S{idx:08d}", f"X{idx:08d}", "Mr.",
            f"SynthFirst{idx}", f"SynthLast{idx}", "", "", "M", "white", "nonhispanic",
            "M" if k % 2 == 0 else "F", "Boston MA US", f"{idx} Private Way", "Boston",
            "Massachusetts", "Suffolk County", "02115", "42.3", "-71.1", "1000", "500",
        ])
        conditions.append(["2019-01-10", "", pid, _enc(idx), "44054006", "Diabetes"])
        medications.append([
            met_start, "", pid, _enc(idx + 9000), _enc(idx),
            "860975", "24 HR Metformin hydrochloride 500 MG Extended Release Oral Tablet",
            "12.00", "10.00", "1", "12.00", "44054006", "Diabetes",
        ])
        observations.append([
            obs_date, pid, _enc(idx), "4548-4",
            "Hemoglobin A1c/Hemoglobin.total in Blood", hba1c_val, hba1c_unit, "numeric",
        ])
        idx += 1

    # 2. Non-qualifying patients covering subtle boundary exclusions
    for k in range(n_non_qualifying):
        pid = _pid(idx)
        birth = "1980-04-01"
        patients.append([
            pid, birth, "", f"888-00-{idx:04d}", f"D{idx:08d}", "", "Ms.",
            f"CtrlFirst{idx}", f"CtrlLast{idx}", "", "", "S", "asian", "nonhispanic",
            "F", "Austin TX US", f"{idx} Control Blvd", "Austin",
            "Texas", "Travis County", "78701", "30.2", "-97.7", "800", "400",
        ])
        if k == 0:
            # Under 18 by 1 day at first metformin START (must NOT count!)
            patients[-1][1] = "2002-05-11"
            conditions.append(["2020-01-01", "", pid, _enc(idx), "44054006", "Diabetes"])
            medications.append(["2020-05-10T10:00:00Z", "", pid, "", _enc(idx), "861004", "Metformin hydrochloride 500 MG Oral Tablet", "5", "5", "1", "5", "", ""])
            observations.append(["2020-08-01T10:00:00Z", pid, _enc(idx), "4548-4", "HbA1c", "7.2", "%", "numeric"])
        elif k == 1:
            # HbA1c on SAME calendar day (must NOT count — strictly later day required!)
            conditions.append(["2019-05-01", "", pid, _enc(idx), "44054006", "Diabetes"])
            medications.append(["2020-06-01T08:00:00Z", "", pid, "", _enc(idx), "861004", "Metformin hydrochloride 500 MG Oral Tablet", "5", "5", "1", "5", "", ""])
            observations.append(["2020-06-01T22:00:00Z", pid, _enc(idx), "4548-4", "HbA1c", "8.1", "%", "numeric"])
        elif k == 2:
            # HbA1c exactly 5.7% (must NOT count — strictly ABOVE 5.7%!)
            conditions.append(["2019-05-01", "", pid, _enc(idx), "44054006", "Diabetes"])
            medications.append(["2020-06-01T08:00:00Z", "", pid, "", _enc(idx), "861004", "Metformin hydrochloride 500 MG Oral Tablet", "5", "5", "1", "5", "", ""])
            observations.append(["2020-09-01T08:00:00Z", pid, _enc(idx), "4548-4", "HbA1c", "5.7", "%", "numeric"])
        else:
            # Different condition (hypertension) + rare condition for <10 suppression tests
            conditions.append(["2019-05-01", "", pid, _enc(idx), "59621000", "Hypertension"])
            if k == 3:
                conditions.append(["2020-01-01", "", pid, _enc(idx), "99999901", "Rare Synthetic Condition"])
            medications.append(["2020-06-01T08:00:00Z", "", pid, "", _enc(idx), "314076", "lisinopril 10 MG Oral Tablet", "4", "4", "1", "4", "", ""])
            observations.append(["2020-09-01T08:00:00Z", pid, "", "QALY", "Quality-Adjusted Life Years", "0.9", "years", "numeric"])
        idx += 1

    if include_edge_cases:
        # Exact duplicate condition & observation row
        conditions.append(list(conditions[0]))
        observations.append(list(observations[0]))
        # Unknown/orphan patient record
        observations.append(["2021-01-01T00:00:00Z", "deadbeef-dead-4000-8000-000000000999", "", "4548-4", "HbA1c", "7.5", "%", "numeric"])
        # Wrong unit for HbA1c
        observations.append(["2021-02-01T00:00:00Z", _pid(1), _enc(1), "4548-4", "HbA1c", "150", "mg/dL", "numeric"])
        # Impossible calendar date (Feb 30)
        observations.append(["2021-02-30T00:00:00Z", _pid(1), _enc(1), "4548-4", "HbA1c", "6.9", "%", "numeric"])
        # Event before birth
        observations.append(["1950-01-01T00:00:00Z", _pid(1), _enc(1), "4548-4", "HbA1c", "6.1", "%", "numeric"])
        # Non-numeric HbA1c
        observations.append(["2021-03-01T00:00:00Z", _pid(1), _enc(1), "4548-4", "HbA1c", "Pending", "%", "text"])

    _write_csv(output_dir / "patients.csv", PATIENTS_HEADER, patients)
    _write_csv(output_dir / "conditions.csv", CONDITIONS_HEADER, conditions)
    _write_csv(output_dir / "medications.csv", MEDICATIONS_HEADER, medications)
    _write_csv(output_dir / "observations.csv", OBSERVATIONS_HEADER, observations)

    return {
        "patients": len(patients),
        "conditions": len(conditions),
        "medications": len(medications),
        "observations": len(observations),
        "expected_answer": n_qualifying,
    }
