"""End-to-end tests proving zero hardcoding, correct SQL/Polars parity, and edge-case fidelity."""

from __future__ import annotations

from pathlib import Path

from clinical_platform.bad_inputs import run_bad_input_tests
from clinical_platform.config import PipelineConfig
from clinical_platform.data_generator import generate_synthetic_cohort
from clinical_platform.drug_normalizer import normalize_generic_drug
from clinical_platform.pipeline import run_pipeline
from clinical_platform.queries import ClinicalQueryEngine, SmallCellSuppressedError
from clinical_platform.unit_normalizer import normalize_hba1c


def test_generic_drug_normalization_variants() -> None:
    assert normalize_generic_drug("24 HR Metformin hydrochloride 500 MG Extended Release Oral Tablet")[0] == "metformin"
    assert normalize_generic_drug("Glucophage 850 MG Oral Tablet")[0] == "metformin"
    assert normalize_generic_drug("Anything", code="861004")[0] == "metformin"
    assert normalize_generic_drug("lisinopril 10 MG Oral Tablet")[0] == "lisinopril"
    assert normalize_generic_drug("amoxicillin 500 MG / clavulanate potassium 125 MG Oral Tablet")[0] == "amoxicillin / clavulanate"
    assert normalize_generic_drug("NDA020800 0.3 ML Epinephrine 1 MG/ML Auto-Injector")[0] == "epinephrine"
    assert normalize_generic_drug("Ampicillin 100 MG/ML Injectable Solution")[0] == "ampicillin"
    assert normalize_generic_drug("Sodium Chloride 9 MG/ML Injectable Solution")[0] == "sodium chloride"
    assert normalize_generic_drug("3 ML Amiodarone hydrocholoride 50 MG/ML Prefilled Syringe")[0] == "amiodarone"
    assert normalize_generic_drug("Verzenio 100 MG Oral Tablet")[0] == "abemaciclib"
    assert normalize_generic_drug("60 ACTUAT Fluticasone propionate 0.25 MG/ACTUAT / salmeterol 0.05 MG/ACTUAT Dry Powder Inhaler")[0] == "fluticasone propionate / salmeterol"
    assert normalize_generic_drug("", None)[0] is None


def test_hba1c_unit_normalization() -> None:
    ok = normalize_hba1c("6.4", "%")
    assert ok.status == "ok" and ok.value == 6.4 and ok.unit == "%"

    conv = normalize_hba1c("48", "mmol/mol")
    assert conv.status == "converted" and conv.unit == "%" and 6.5 <= conv.value <= 6.6

    bad_unit = normalize_hba1c("140", "mg/dL")
    assert bad_unit.status == "incompatible_unit" and bad_unit.value is None

    bad_val = normalize_hba1c("99.9", "%")
    assert bad_val.status == "implausible_value" and bad_val.value is None

    non_num = normalize_hba1c("Pending", "%")
    assert non_num.status == "non_numeric" and non_num.value is None


def test_end_to_end_pipeline_and_sql_parity(tmp_path: Path) -> None:
    in_dir = tmp_path / "synthetic_in"
    out_dir = tmp_path / "synthetic_out"
    truth = generate_synthetic_cohort(in_dir, n_qualifying=14, n_non_qualifying=8, include_edge_cases=True)

    report = run_pipeline(PipelineConfig(input_dir=in_dir, output_dir=out_dir, enable_date_shift=True))

    # Ground-truth exactness (proves exact 18th birthday, strictly later day, >5.7, IFCC mmol/mol conversion!)
    assert report["research_question_answer"] == truth["expected_answer"]
    assert report["date_shift_invariance_verified"] is True
    assert report["phi_leak_scan"]["passed"] is True, report["phi_leak_scan"]

    # SQLite SQL query must agree 100% with Polars in-memory calculation
    engine = ClinicalQueryEngine(out_dir / "clinical_clean.db")
    sql_res = engine.get_research_question()
    assert sql_res["patient_count"] == truth["expected_answer"]

    # Small-cell suppression must refuse rare condition (n = 1 < 10)
    try:
        engine.count_by_diagnosis("99999901")
        raise AssertionError("Expected SmallCellSuppressedError for rare condition")
    except SmallCellSuppressedError:
        pass

    # Bad rows must be quarantined explicitly (never silently dropped)
    obs_rules = report["rule_impact"]["observations.csv"]
    assert obs_rules["exact_duplicate_row"] == 1
    assert obs_rules["unknown_patient"] == 1
    assert obs_rules["incompatible_unit"] == 1
    assert obs_rules["impossible_date"] == 1
    assert obs_rules["event_before_birth"] == 1
    assert obs_rules["non_numeric_hba1c_value"] == 1
    assert obs_rules["unit_converted"] == 1


def test_reusable_different_folder(tmp_path: Path) -> None:
    # Run with a totally different patient count to prove zero hardcoded answers
    in_dir = tmp_path / "hidden_like"
    out_dir = tmp_path / "hidden_out"
    truth = generate_synthetic_cohort(in_dir, n_qualifying=21, n_non_qualifying=5, include_edge_cases=True)

    report = run_pipeline(PipelineConfig(input_dir=in_dir, output_dir=out_dir, enable_date_shift=True))
    assert report["research_question_answer"] == truth["expected_answer"]
    assert report["phi_leak_scan"]["passed"] is True


def test_bad_input_suite_all_pass() -> None:
    results = run_bad_input_tests()
    assert len(results) >= 6
    assert all(r["passed"] for r in results), results
