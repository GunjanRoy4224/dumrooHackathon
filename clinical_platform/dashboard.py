"""Streamlit Audit, Privacy & Structured Cohort Explorer for Mini Clinical Data Platform.

All queries execute through the shared `ClinicalQueryEngine` (same validation &
small-cell suppression `n >= 10` enforced by FastAPI). No hardcoded answers or PII.

Launch:
    streamlit run clinical_platform/dashboard.py
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pandas as pd
import streamlit as st

from clinical_platform.bad_inputs import run_bad_input_tests
from clinical_platform.queries import ClinicalQueryEngine, SmallCellSuppressedError

st.set_page_config(page_title="Mini Clinical Data Platform", page_icon="🏥", layout="wide")

DEFAULT_OUT = Path(os.environ.get("CLINICAL_OUTPUT_DIR", "output"))
st.title("🏥 Mini Clinical Data Platform")
st.caption("Privacy-preserving clinical ETL, structured cohort query builder, quarantine lineage & red-team audit suite")

out_dir_str = st.sidebar.text_input("Pipeline Output Folder", value=str(DEFAULT_OUT))
out_dir = Path(out_dir_str)
db_path = out_dir / "clinical_clean.db"
report_path = out_dir / "pipeline_report.json"

if not db_path.exists() or not report_path.exists():
    st.warning(
        f"No pipeline output found in `{out_dir}`. Run:\n\n"
        f"`python -m clinical_platform run --input <csv_folder> --out {out_dir}`"
    )
    st.stop()

try:
    report = json.loads(report_path.read_text(encoding="utf-8"))
    engine = ClinicalQueryEngine(db_path)
except Exception as exc:
    st.error(f"Unable to load pipeline outputs from `{out_dir}`: {exc}")
    st.stop()

# Top KPI Strip
col1, col2, col3, col4, col5 = st.columns(5)
col1.metric("Research Answer", f"{report['research_question_answer']:,}")
col2.metric("Valid Patients", f"{report['clean_row_counts']['patients.csv']:,}")
col3.metric("Quarantined Rows", f"{report['quarantined_row_count']:,}")
col4.metric(
    "Date-Shift Invariant",
    "PASS" if report["date_shift_invariance_verified"] else "FAIL",
)
leak_info = report.get("phi_leak_scan", {"passed": False, "total_findings": -1})
col5.metric(
    "PHI Leak Scan",
    "0 LEAKS" if leak_info["passed"] else f"{leak_info['total_findings']} FOUND",
)

tabs = st.tabs([
    "Cohort Answer & Funnel",
    "Normalization & Quarantine",
    "Research Query Builder",
    "Bad-Input Red-Team Suite",
    "Date-Shift & Differencing",
])

with tabs[0]:
    st.subheader("Primary Research Question")
    st.info(
        "**How many patients aged ≥ 18 when they started metformin, with type 2 diabetes "
        "(SNOMED `44054006`), had at least one HbA1c (`4548-4`, in `%`) strictly above `5.7%` "
        "on a later calendar day than their earliest metformin `START` date?**"
    )
    try:
        funnel_df = pd.DataFrame(engine.get_cohort_funnel())
        st.dataframe(funnel_df, use_container_width=True, hide_index=True)
        chart_df = funnel_df[funnel_df["patient_count"].notna()].set_index("step_name")["patient_count"]
        st.bar_chart(chart_df)
    except Exception as exc:
        st.error(f"Failed to compute funnel: {exc}")
    st.caption(
        f"ETL time: **{report['elapsed_seconds']}s** across {sum(report['raw_row_counts'].values()):,} raw rows "
        f"| Salt source: `{report.get('salt_source', 'unknown')}` "
        f"| Boundary shift adjustments: `{report.get('date_shift_boundary_adjustments', 0)}`."
    )

with tabs[1]:
    st.subheader("Raw vs. Clean Row Counts")
    counts_df = pd.DataFrame([
        {
            "file": f,
            "raw_rows": report["raw_row_counts"][f],
            "clean_rows": report["clean_row_counts"][f],
            "quarantined_or_removed": report["raw_row_counts"][f] - report["clean_row_counts"][f],
        }
        for f in report["raw_row_counts"]
    ])
    st.dataframe(counts_df, use_container_width=True, hide_index=True)

    st.subheader("Rule-by-Rule Impact Report")
    st.dataframe(pd.DataFrame(engine.rule_impact_summary()), use_container_width=True, hide_index=True)

    st.subheader("Quarantine Breakdown (PHI-Free)")
    q_sum = engine.quarantine_summary()
    if q_sum:
        st.dataframe(pd.DataFrame(q_sum), use_container_width=True, hide_index=True)
    else:
        st.success("Zero rows quarantined.")

with tabs[2]:
    st.subheader("Structured Multi-Criteria Cohort Query Builder (Enforces n ≥ 10)")
    st.caption(
        "Runs live parameterized SQL through the shared `ClinicalQueryEngine` (identical validation "
        "and small-cell suppression as FastAPI). Combination drugs are excluded in `exact` mode; switch "
        "to `contains` to include multi-ingredient drugs (e.g., `sitagliptin / metformin`)."
    )
    with st.form("cohort_builder_form"):
        f1, f2, f3 = st.columns(3)
        with f1:
            c_snomed = st.text_input("SNOMED Diagnosis Code", value="44054006", max_chars=64)
            c_drug = st.text_input("Generic Medication Name", value="metformin", max_chars=128)
            c_match = st.selectbox("Drug Match Mode", ["exact", "contains"], index=0)
        with f2:
            c_loinc = st.text_input("LOINC Lab Code", value="4548-4", max_chars=64)
            c_op = st.selectbox("Lab Operator", [">", ">=", "<", "<=", "="], index=0)
            c_thresh = st.number_input("Lab Threshold", value=5.7, step=0.1)
        with f3:
            c_unit = st.text_input("Lab Unit (blank = any)", value="%", max_chars=32)
            c_min_age = st.number_input("Min Age at First Rx", min_value=0, max_value=120, value=18, step=1)
            use_max_age = st.checkbox("Apply Max Age Filter", value=False)
            c_max_age = st.number_input("Max Age at First Rx", min_value=0, max_value=120, value=65, step=1, disabled=not use_max_age)
        c_strict_after = st.checkbox("Require lab observation on a strictly LATER calendar day than first Rx", value=True)
        run_cohort = st.form_submit_button("Run Cohort Query", type="primary")

    if run_cohort:
        try:
            res = engine.count_cohort(
                snomed_code=c_snomed,
                generic_drug=c_drug,
                drug_match_mode=c_match,
                loinc_code=c_loinc,
                lab_operator=c_op,
                lab_threshold=float(c_thresh),
                lab_unit=c_unit,
                min_age=int(c_min_age),
                max_age=int(c_max_age) if use_max_age else None,
                strictly_after_rx=c_strict_after,
            )
            st.success(f"Matching distinct patients: **{res['patient_count']:,}**")
            st.json(res)
        except SmallCellSuppressedError as exc:
            st.error(f"BLOCKED (403 Small-Cell Suppression): {exc}")
        except ValueError as exc:
            st.warning(f"Invalid query parameters (400): {exc}")
        except Exception as exc:
            st.error(f"Query failed: {exc}")

    st.divider()
    st.subheader("Single-Dimension Lookups (Enforces n ≥ 10)")
    c1, c2 = st.columns(2)
    with c1:
        snomed = st.text_input("Diagnosis SNOMED Code", value="44054006", max_chars=64, key="s_diag")
        if st.button("Count by Diagnosis"):
            try:
                st.success(engine.count_by_diagnosis(snomed))
            except SmallCellSuppressedError as exc:
                st.error(f"BLOCKED (403): {exc}")

        drug = st.text_input("Generic Drug Name", value="metformin", max_chars=128, key="s_drug")
        if st.button("Count by Drug"):
            try:
                st.success(engine.count_by_drug(drug))
            except SmallCellSuppressedError as exc:
                st.error(f"BLOCKED (403): {exc}")

    with c2:
        loinc = st.text_input("Lab LOINC Code", value="4548-4", max_chars=64, key="s_loinc")
        op = st.selectbox("Operator", [">", ">=", "<", "<=", "="], index=0, key="s_op")
        thresh = st.number_input("Threshold", value=5.7, step=0.1, key="s_thresh")
        unit = st.text_input("Unit (optional)", value="%", max_chars=32, key="s_unit")
        if st.button("Count by Lab"):
            try:
                st.success(engine.count_by_lab(loinc, op, float(thresh), unit or None))
            except SmallCellSuppressedError as exc:
                st.error(f"BLOCKED (403): {exc}")

    st.divider()
    st.subheader("Top Conditions & Generic Medications (n ≥ 10 only)")
    tc1, tc2 = st.columns(2)
    with tc1:
        st.dataframe(pd.DataFrame(engine.top_conditions(12)), use_container_width=True, hide_index=True)
    with tc2:
        st.dataframe(pd.DataFrame(engine.top_drugs(12)), use_container_width=True, hide_index=True)

with tabs[3]:
    st.subheader("Adversarial Bad-Input & Privacy Red-Team Suite")
    if st.button("Run All 6 Verification Tests"):
        with st.spinner("Running isolated adversarial tests..."):
            results = run_bad_input_tests()
        st.dataframe(pd.DataFrame(results), use_container_width=True, hide_index=True)
        if all(r["passed"] for r in results):
            st.success("All bad-input, suppression, PHI-redaction, and date-shift invariance tests PASSED.")

with tabs[4]:
    st.subheader("Bonus #1: Per-Patient Date-Shift Invariance")
    d1, d2 = st.columns(2)
    with d1:
        st.markdown("**Unshifted Funnel (in-memory pre-shift)**")
        st.json(report["cohort_funnel_unshifted"])
    with d2:
        st.markdown(f"**Shifted Funnel ({report['date_shift_range_days']} days)**")
        st.json(report["cohort_funnel_final"])

    st.subheader("Multi-Query Differencing Attack Defense")
    st.json(engine.demonstrate_differencing_risk())

    st.subheader("Bonus #2: Automated PHI Leak Scanner")
    st.json(leak_info)
