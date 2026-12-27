"""Comprehensive 20-area regression, clinical, security, and atomicity test suite."""

from __future__ import annotations

import csv
import os
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from unittest.mock import patch

import polars as pl
import pytest

from clinical_platform.config import PipelineConfig
from clinical_platform.data_generator import (
    CONDITIONS_HEADER,
    MEDICATIONS_HEADER,
    OBSERVATIONS_HEADER,
    PATIENTS_HEADER,
    generate_synthetic_cohort,
)
from clinical_platform.pipeline import (
    DateShiftInvarianceError,
    _choose_invariant_shift_days,
    _validate_iso_date,
    _write_sqlite_store_atomic,
    run_pipeline,
)
from clinical_platform.privacy import make_pseudo_id
from clinical_platform.queries import ClinicalQueryEngine, SmallCellSuppressedError


def _wcsv(path: Path, header: list[str], rows: list[list[str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)


def _pat(pid: str, dob: str, idx: int = 1) -> list[str]:
    return [
        pid, dob, "", f"777-22-{idx:04d}", f"DL{idx:06d}", f"PP{idx:06d}", "Mx.",
        f"TestF{idx}", f"TestL{idx}", "", "", "S", "white", "nonhispanic",
        "F", "CityX MA US", f"{idx} Secret Ave", "CityX", "MA", "CountyX", "02111",
        "42.3", "-71.0", "100", "50",
    ]


def _build_leap_boundary_dataset(d: Path) -> int:
    """Build synthetic boundary dataset including E08, E10, E11, combo meds, exact 5.7/5.7001, non-UTC tz."""
    pts, conds, meds, obss = [], [], [], []
    # Qualifying patients (expected = 10)
    cases = [
        ("q1_5_7001", "1980-01-01", "2020-01-10T09:00:00Z", "2020-02-01T09:00:00Z", "5.7001", "%", "2019-01-01", "860975", "24 HR Metformin hydrochloride 500 MG Extended Release Oral Tablet", True),
        ("q2_next_day", "1980-01-01", "2020-01-10T23:59:00Z", "2020-01-11T00:01:00Z", "6.2", "%", "2019-01-01", "860975", "24 HR Metformin hydrochloride 500 MG Extended Release Oral Tablet", True),
        ("q3_t2d_after", "1980-01-01", "2020-01-10T09:00:00Z", "2020-03-01T09:00:00Z", "6.9", "%", "2021-06-01", "860975", "24 HR Metformin hydrochloride 500 MG Extended Release Oral Tablet", True),
        ("q4_bday_18", "2002-05-10", "2020-05-10T09:00:00Z", "2020-06-01T09:00:00Z", "7.0", "%", "2019-01-01", "860975", "24 HR Metformin hydrochloride 500 MG Extended Release Oral Tablet", True),
        ("q5_leap_mar01", "2000-02-29", "2018-03-01T09:00:00Z", "2018-06-01T09:00:00Z", "7.2", "%", "2019-01-01", "860975", "24 HR Metformin hydrochloride 500 MG Extended Release Oral Tablet", True),
        ("q6_glucophage", "1980-01-01", "2020-01-10T09:00:00Z", "2020-02-01T09:00:00Z", "7.4", "%", "2019-01-01", "999777", "Glucophage 500 MG Oral Tablet", True),
        ("q7_mmol_mol", "1980-01-01", "2020-01-10T09:00:00Z", "2020-02-01T09:00:00Z", "39", "mmol/mol", "2019-01-01", "860975", "24 HR Metformin hydrochloride 500 MG Extended Release Oral Tablet", True),
        ("q8_multi_a1c", "1980-01-01", "2020-01-10T09:00:00Z", "2020-02-01T09:00:00Z", "6.5", "%", "2019-01-01", "860975", "24 HR Metformin hydrochloride 500 MG Extended Release Oral Tablet", True),
        ("q9_non_utc_next", "1980-01-01", "2020-01-10T23:30:00-05:00", "2020-01-11T01:00:00-05:00", "6.5", "%", "2019-01-01", "860975", "24 HR Metformin hydrochloride 500 MG Extended Release Oral Tablet", True),
        ("q10_adult_older", "1960-07-04", "2019-03-01T08:00:00Z", "2019-09-01T08:00:00Z", "6.8", "%", "2018-01-01", "860975", "24 HR Metformin hydrochloride 500 MG Extended Release Oral Tablet", True),
        # Non-qualifying boundary exclusions
        ("n1_exact_5_7", "1980-01-01", "2020-01-10T09:00:00Z", "2020-02-01T09:00:00Z", "5.7", "%", "2019-01-01", "860975", "24 HR Metformin hydrochloride 500 MG Extended Release Oral Tablet", False),
        ("n2_same_day", "1980-01-01", "2020-01-10T01:00:00Z", "2020-01-10T23:59:59Z", "8.5", "%", "2019-01-01", "860975", "24 HR Metformin hydrochloride 500 MG Extended Release Oral Tablet", False),
        ("n3_non_utc_same", "1980-01-01", "2020-01-10T01:00:00-05:00", "2020-01-10T23:30:00-05:00", "8.0", "%", "2019-01-01", "860975", "24 HR Metformin hydrochloride 500 MG Extended Release Oral Tablet", False),
        ("n4_bday_17", "2002-05-11", "2020-05-10T09:00:00Z", "2020-06-01T09:00:00Z", "7.0", "%", "2019-01-01", "860975", "24 HR Metformin hydrochloride 500 MG Extended Release Oral Tablet", False),
        ("n5_multi_met_17", "2002-05-11", "2020-05-10T09:00:00Z", "2021-07-01T09:00:00Z", "7.5", "%", "2019-01-01", "860975", "24 HR Metformin hydrochloride 500 MG Extended Release Oral Tablet", False),
        ("n6_leap_feb28", "2000-02-29", "2018-02-28T09:00:00Z", "2018-06-01T09:00:00Z", "7.2", "%", "2019-01-01", "860975", "24 HR Metformin hydrochloride 500 MG Extended Release Oral Tablet", False),
        ("n7_combo_met", "1980-01-01", "2020-01-10T09:00:00Z", "2020-02-01T09:00:00Z", "7.4", "%", "2019-01-01", "999888", "sitagliptin 50 MG / metformin hydrochloride 500 MG Oral Tablet", False),
    ]
    for i, (pid, dob, m_dt, o_dt, val, unit, t2d_dt, m_code, m_desc, _) in enumerate(cases, start=1):
        pts.append(_pat(pid, dob, i))
        conds.append([t2d_dt, "", pid, "e1", "44054006", "Diabetes"])
        meds.append([m_dt, "", pid, "p1", "e1", m_code, m_desc, "10", "5", "1", "10", "44054006", "Diabetes"])
        if pid == "n5_multi_met_17":
            meds.append(["2021-06-01T09:00:00Z", "", pid, "p1", "e1", m_code, m_desc, "10", "5", "1", "10", "44054006", "Diabetes"])
        obss.append([o_dt, pid, "e1", "4548-4", "HbA1c", val, unit, "numeric"])
        if pid == "q8_multi_a1c":
            obss.append(["2020-04-01T09:00:00Z", pid, "e1", "4548-4", "HbA1c", "8.9", "%", "numeric"])

    # Missing birthdate patient
    pts.append(_pat("bad_nobirth", "", 99))
    # Duplicate observation
    obss.append(list(obss[0]))
    # Orphan in medications
    meds.append(["2020-01-10T09:00:00Z", "", "orphan_uuid", "p1", "e1", "860975", "Metformin", "1", "1", "1", "1", "", ""])

    _wcsv(d / "patients.csv", PATIENTS_HEADER, pts)
    _wcsv(d / "conditions.csv", CONDITIONS_HEADER, conds)
    _wcsv(d / "medications.csv", MEDICATIONS_HEADER, meds)
    _wcsv(d / "observations.csv", OBSERVATIONS_HEADER, obss)
    return sum(1 for c in cases if c[-1])


# 1. Leap-year boundary & 100-salt invariance regression tests
def test_leap_year_date_shift_100_salts(tmp_path: Path, monkeypatch) -> None:
    in_dir = tmp_path / "leap_in"
    expected = _build_leap_boundary_dataset(in_dir)
    assert expected == 10

    # Direct unit test of _choose_invariant_shift_days across EVERY offset in [-365, -30]
    for base in range(-365, -29):
        for birth, met, exp_adult in [
            ("2002-05-11", "2020-05-10", False),  # E07/E08
            ("2002-05-10", "2020-05-10", True),   # E06
            ("2000-02-29", "2018-02-28", False),  # E10
            ("2000-02-29", "2018-03-01", True),   # E11
        ]:
            chosen = _choose_invariant_shift_days(birth, met, base, -365, -30, 1880)
            from datetime import date, timedelta
            sb = date.fromisoformat(birth) + timedelta(days=chosen)
            sm = date.fromisoformat(met) + timedelta(days=chosen)
            got_adult = (sm.year - sb.year - ((sm.month, sm.day) < (sb.month, sb.day))) >= 18
            assert got_adult == exp_adult, f"Failed for {birth}/{met} base={base} chosen={chosen}"

    # Full end-to-end pipeline invariance across 100 distinct salts
    for i in range(100):
        monkeypatch.setenv("CLINICAL_PLATFORM_SALT", f"salt-regression-{i}")
        out_dir = tmp_path / f"out_{i}"
        rep = run_pipeline(PipelineConfig(input_dir=in_dir, output_dir=out_dir, enable_date_shift=True))
        assert rep["date_shift_invariance_verified"] is True
        assert rep["cohort_funnel_unshifted"]["hba1c_gt_5_7_after_first_met"] == expected
        assert rep["research_question_answer"] == expected
        assert rep["phi_leak_scan"]["passed"] is True


# 2. Strict full-string date/timestamp validation
@pytest.mark.parametrize(
    "raw,ok",
    [
        ("2020-01-01", True),
        ("2020-01-01T23:59:59Z", True),
        ("2020-01-01T23:30:00-05:00", True),
        ("2020-01-01 08:15:30.123+05:30", True),
        ("2000-02-29", True),
        ("2020-01-01NOTADATE", False),
        ("2020-01-01 extra", False),
        ("2020-02-30", False),
        ("2020-13-01", False),
        ("2020-01-01T25:00:00Z", False),
        ("2020/01/01", False),
        ("2099-01-01", False),
        ("1800-01-01", False),
    ],
)
def test_strict_date_validation(raw: str, ok: bool) -> None:
    d, err = _validate_iso_date(raw, 1880, 2026)
    if ok:
        assert d is not None and err is None
    else:
        assert d is None and err is not None


def test_pipeline_rejects_trailing_garbage_dates(tmp_path: Path) -> None:
    in_dir = tmp_path / "td_in"
    out_dir = tmp_path / "td_out"
    generate_synthetic_cohort(in_dir, n_qualifying=10, n_non_qualifying=2, include_edge_cases=False)
    with (in_dir / "conditions.csv").open("a", newline="", encoding="utf-8") as f:
        csv.writer(f).writerow(["2020-01-01NOTADATE", "", "00000000-0000-4000-8000-000000000001", "e1", "44054006", "Diabetes"])
    rep = run_pipeline(PipelineConfig(input_dir=in_dir, output_dir=out_dir))
    assert rep["rule_impact"]["conditions.csv"].get("invalid_date_format", 0) == 1


# 3. Malformed CSV, zero-byte CSV, missing required header handling
def test_malformed_csv_row_quarantined(tmp_path: Path) -> None:
    in_dir = tmp_path / "mal_in"
    out_dir = tmp_path / "mal_out"
    truth = generate_synthetic_cohort(in_dir, n_qualifying=10, n_non_qualifying=2, include_edge_cases=False)
    with (in_dir / "conditions.csv").open("a", encoding="utf-8") as f:
        # Too many fields + broken quoting
        f.write("2020-01-01,,00000000-0000-4000-8000-000000000001,e1,44054006,Diabetes,EXTRA1,EXTRA2\n")
        f.write('2020-01-01,,00000000-0000-4000-8000-000000000001,e1,44054006,"Unclosed quote\n')
    rep = run_pipeline(PipelineConfig(input_dir=in_dir, output_dir=out_dir))
    assert rep["research_question_answer"] == truth["expected_answer"]
    c_rules = rep["rule_impact"]["conditions.csv"]
    assert c_rules.get("wrong_field_count", 0) == 1
    assert c_rules.get("malformed_csv_quoting", 0) == 1
    assert rep["phi_leak_scan"]["passed"] is True


def test_zero_byte_and_missing_header_fail_fast(tmp_path: Path) -> None:
    in_dir = tmp_path / "zb_in"
    generate_synthetic_cohort(in_dir, n_qualifying=1, n_non_qualifying=1, include_edge_cases=False)
    (in_dir / "patients.csv").write_text("", encoding="utf-8")
    with pytest.raises(ValueError, match="0 bytes"):
        run_pipeline(PipelineConfig(input_dir=in_dir, output_dir=tmp_path / "out1"))

    in_dir2 = tmp_path / "mh_in"
    generate_synthetic_cohort(in_dir2, n_qualifying=1, n_non_qualifying=1, include_edge_cases=False)
    _wcsv(in_dir2 / "patients.csv", ["Id", "GENDER"], [["p1", "M"]])
    with pytest.raises(ValueError, match="missing required column"):
        run_pipeline(PipelineConfig(input_dir=in_dir2, output_dir=tmp_path / "out2"))


# 4. Atomic SQLite replacement preserves previous valid DB on failure
def test_atomic_sqlite_preserves_prior_db_on_failure(tmp_path: Path) -> None:
    in_dir = tmp_path / "at_in"
    out_dir = tmp_path / "at_out"
    generate_synthetic_cohort(in_dir, n_qualifying=11, n_non_qualifying=2, include_edge_cases=False)
    rep1 = run_pipeline(PipelineConfig(input_dir=in_dir, output_dir=out_dir))
    db_path = out_dir / "clinical_clean.db"
    orig_bytes = db_path.read_bytes()

    # Simulate failure inside os.replace during atomic swap
    with patch("clinical_platform.pipeline.os.replace", side_effect=OSError("Simulated swap failure")):
        with pytest.raises(OSError, match="Simulated swap failure"):
            _write_sqlite_store_atomic(
                db_path=db_path,
                patients_df=pl.DataFrame(schema={"patient_id": pl.String, "birth_date": pl.String, "death_date": pl.String, "gender": pl.String, "race": pl.String, "ethnicity": pl.String, "source_row": pl.Int64}),
                conditions_df=pl.DataFrame(schema={"patient_id": pl.String, "code": pl.String, "description": pl.String, "start_date": pl.String, "stop_date": pl.String, "source_row": pl.Int64}),
                medications_df=pl.DataFrame(schema={"patient_id": pl.String, "code": pl.String, "generic_name": pl.String, "description_raw": pl.String, "start_date": pl.String, "stop_date": pl.String, "reason_code": pl.String, "norm_method": pl.String, "source_row": pl.Int64}),
                observations_df=pl.DataFrame(schema={"patient_id": pl.String, "code": pl.String, "description": pl.String, "obs_date": pl.String, "value_numeric": pl.Float64, "value_text": pl.String, "unit": pl.String, "unit_converted": pl.Boolean, "source_row": pl.Int64}),
                quarantine_df=pl.DataFrame(schema={"source_file": pl.String, "source_row": pl.Int64, "pseudo_patient_id": pl.String, "rule_code": pl.String, "reason": pl.String, "detail": pl.String}),
                rule_summary_df=pl.DataFrame(schema={"source_file": pl.String, "rule_name": pl.String, "rows_affected": pl.Int64}),
                metadata={"x": 1},
            )
    assert db_path.exists()
    assert db_path.read_bytes() == orig_bytes
    assert ClinicalQueryEngine(db_path).get_research_question()["patient_count"] == rep1["research_question_answer"]


# 5. Stable pseudonymous IDs across repeated runs (auto salt file & explicit env var)
def test_stable_pseudonymous_ids_across_runs(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("CLINICAL_PLATFORM_SALT", raising=False)
    in_dir = tmp_path / "sid_in"
    out_dir = tmp_path / "sid_out"
    generate_synthetic_cohort(in_dir, n_qualifying=10, n_non_qualifying=2, include_edge_cases=False)

    r1 = run_pipeline(PipelineConfig(input_dir=in_dir, output_dir=out_dir))
    ids1 = set(pl.read_parquet(out_dir / "patients.parquet")["patient_id"].to_list())
    r2 = run_pipeline(PipelineConfig(input_dir=in_dir, output_dir=out_dir))
    ids2 = set(pl.read_parquet(out_dir / "patients.parquet")["patient_id"].to_list())

    assert r1["salt_source"] == "generated_salt_file"
    assert r2["salt_source"] == "salt_file"
    assert ids1 == ids2 and len(ids1) == 12
    assert r1["phi_leak_scan"]["passed"] is True
    assert r2["phi_leak_scan"]["passed"] is True


# 6. Multi-criteria cohort age range, combo drug mode, and validation
def test_cohort_age_range_and_combo_mode(tmp_path: Path) -> None:
    in_dir = tmp_path / "cr_in"
    out_dir = tmp_path / "cr_out"
    _build_leap_boundary_dataset(in_dir)
    run_pipeline(PipelineConfig(input_dir=in_dir, output_dir=out_dir))
    eng = ClinicalQueryEngine(out_dir / "clinical_clean.db")

    # Exact mode = 10; contains mode includes combo sitagliptin/metformin = 11!
    assert eng.count_cohort(drug_match_mode="exact")["patient_count"] == 10
    assert eng.count_cohort(drug_match_mode="contains")["patient_count"] == 11

    # Age range validation
    with pytest.raises(ValueError, match="between 0 and 120"):
        eng.count_cohort(min_age=-1)
    with pytest.raises(ValueError, match="greater than or equal to min_age"):
        eng.count_cohort(min_age=50, max_age=30)

    # Max age filter applied properly (count=1 < 10 -> suppressed!)
    with pytest.raises(SmallCellSuppressedError):
        eng.count_cohort(min_age=18, max_age=19)


# 7. Live HTTP API: oversized URL rejection (414), /health still responsive, unknown param rejection (400), max_age
def test_live_http_api_hardening(tmp_path: Path) -> None:
    in_dir = tmp_path / "api_in"
    out_dir = tmp_path / "api_out"
    generate_synthetic_cohort(in_dir, n_qualifying=12, n_non_qualifying=4, include_edge_cases=False)
    run_pipeline(PipelineConfig(input_dir=in_dir, output_dir=out_dir))
    db_path = out_dir / "clinical_clean.db"

    port = 8779
    env = os.environ.copy()
    env["CLINICAL_DB_PATH"] = str(db_path)
    repo = Path(__file__).resolve().parent.parent
    proc = subprocess.Popen(
        [sys.executable, "-m", "clinical_platform", "serve", "--db", str(db_path), "--port", str(port)],
        cwd=str(repo),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=env,
    )
    try:
        base = f"http://127.0.0.1:{port}"
        for _ in range(30):
            try:
                with urllib.request.urlopen(base + "/health", timeout=2) as r:
                    if r.status == 200:
                        break
            except Exception:
                time.sleep(0.2)

        def _get(path: str) -> tuple[int, str]:
            try:
                with urllib.request.urlopen(base + path, timeout=5) as r:
                    return r.status, r.read().decode("utf-8")
            except urllib.error.HTTPError as e:
                return e.code, e.read().decode("utf-8")

        # Unknown parameter must be REJECTED (400), never silently ignored!
        st, body = _get("/query/cohort?age_max=50")
        assert st == 400 and "age_max" in body

        # Valid max_age works
        st, body = _get("/query/cohort?min_age=18&max_age=80")
        assert st == 200 and '"patient_count":12' in body.replace(" ", "")

        # Conflicting min_age > max_age -> 400
        st, _ = _get("/query/cohort?min_age=60&max_age=30")
        assert st == 400

        # Small-count suppression (rare code -> 403)
        st, _ = _get("/query/diagnosis?snomed_code=99999901")
        assert st == 403

        # SQL injection -> safe 0
        st, body = _get("/query/diagnosis?snomed_code=" + urllib.parse.quote("44054006' OR '1'='1"))
        assert st == 200 and '"patient_count":0' in body.replace(" ", "")

        # Oversized 10,000-char param -> cleanly rejected with HTTP 414 AND /health stays fast!
        st_big, body_big = _get("/query/diagnosis?snomed_code=" + "A" * 10000)
        assert st_big == 414 and "maximum allowed length" in body_big.lower()

        # Verify /health responds immediately after oversized attack!
        t0 = time.perf_counter()
        st_h, _ = _get("/health")
        assert st_h == 200 and (time.perf_counter() - t0) < 2.0

        # Also test 2,000-char URL (below uvicorn h11 buffer, caught by our ASGI middleware -> exact 414!)
        st_mid, _ = _get("/query/diagnosis?snomed_code=" + "B" * 2000)
        assert st_mid == 414
        st_h2, _ = _get("/health")
        assert st_h2 == 200
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


# 8. Real dataset regression test (runs automatically if data/ exists locally)
def test_real_coherent_dataset_if_present(tmp_path: Path) -> None:
    real_data = Path(__file__).resolve().parent.parent / "data"
    if not (real_data / "patients.csv").exists():
        pytest.skip("Coherent dataset not present locally")
    rep = run_pipeline(PipelineConfig(input_dir=real_data, output_dir=tmp_path / "real_out"))
    assert rep["date_shift_invariance_verified"] is True
    assert rep["phi_leak_scan"]["passed"] is True
    assert rep["quarantined_row_count"] == 1319
    assert rep["research_question_answer"] == rep["cohort_funnel_unshifted"]["hba1c_gt_5_7_after_first_met"]
