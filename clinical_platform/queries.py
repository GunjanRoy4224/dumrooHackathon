"""Privacy-preserving aggregate query engine enforcing minimum cell size (n >= 10).

NEVER returns individual patient rows or raw records.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

from .config import (
    DIABETES_SNOMED_CODE,
    HBA1C_CANONICAL_UNIT,
    HBA1C_LOINC_CODE,
    METFORMIN_GENERIC_NAME,
    MIN_CELL_SIZE,
)

SQL_DIR = Path(__file__).parent / "sql"


class SmallCellSuppressedError(Exception):
    """Raised when an aggregate query matches fewer than `min_cell_size` patients."""

    def __init__(self, message: str = "Suppressed: cohort size is below minimum privacy threshold (10).") -> None:
        super().__init__(message)


class ClinicalQueryEngine:
    """Read-only SQLite aggregate query interface."""

    def __init__(self, db_path: Path, min_cell_size: int = MIN_CELL_SIZE) -> None:
        self.db_path = db_path
        self.min_cell_size = min_cell_size

    def _connect(self):
        conn = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True, timeout=5.0)
        conn.execute("PRAGMA busy_timeout = 5000;")
        conn.row_factory = sqlite3.Row
        return closing(conn)

    def _enforce_threshold(self, count: int) -> int:
        if 0 < count < self.min_cell_size:
            raise SmallCellSuppressedError(
                f"Query refused: matched fewer than {self.min_cell_size} patients "
                "(small-cell suppression protects against re-identification)."
            )
        return count

    def get_metadata(self) -> dict[str, Any]:
        with self._connect() as conn:
            rows = conn.execute("SELECT key, value FROM pipeline_metadata;").fetchall()
        return {r["key"]: json.loads(r["value"]) for r in rows}

    def get_research_question(self, enforce_privacy: bool = True) -> dict[str, Any]:
        sql = (SQL_DIR / "01_research_question.sql").read_text(encoding="utf-8")
        with self._connect() as conn:
            count = int(conn.execute(sql).fetchone()[0])
        if enforce_privacy:
            self._enforce_threshold(count)
        return {
            "question": (
                "Patients aged >=18 at first metformin start, with type 2 diabetes "
                f"(SNOMED {DIABETES_SNOMED_CODE}), having >=1 HbA1c (LOINC {HBA1C_LOINC_CODE}) "
                f"> 5.7{HBA1C_CANONICAL_UNIT} strictly after their first metformin calendar day"
            ),
            "patient_count": count,
        }

    def get_cohort_funnel(self, enforce_privacy: bool = True) -> list[dict[str, Any]]:
        sql = (SQL_DIR / "02_cohort_funnel.sql").read_text(encoding="utf-8")
        with self._connect() as conn:
            rows = conn.execute(sql).fetchall()
        result = []
        for r in rows:
            cnt = int(r["patient_count"])
            suppressed = 0 < cnt < self.min_cell_size
            if enforce_privacy and suppressed:
                result.append(
                    {
                        "step_order": r["step_order"],
                        "step_name": r["step_name"],
                        "patient_count": None,
                        "suppressed": True,
                        "note": f"< {self.min_cell_size} (suppressed)",
                    }
                )
            else:
                result.append(
                    {
                        "step_order": r["step_order"],
                        "step_name": r["step_name"],
                        "patient_count": cnt,
                        "suppressed": False,
                    }
                )
        return result

    def count_by_diagnosis(self, snomed_code: str) -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(DISTINCT patient_id) FROM conditions WHERE code = ?;",
                (snomed_code.strip(),),
            ).fetchone()
        cnt = self._enforce_threshold(int(row[0]))
        return {"snomed_code": snomed_code.strip(), "patient_count": cnt}

    def count_by_drug(self, generic_name: str) -> dict[str, Any]:
        drug = generic_name.strip().lower()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(DISTINCT patient_id) FROM medications WHERE generic_name = ?;",
                (drug,),
            ).fetchone()
        cnt = self._enforce_threshold(int(row[0]))
        return {"generic_name": drug, "patient_count": cnt}

    def count_by_lab(
        self,
        loinc_code: str,
        operator: str,
        threshold: float,
        unit: str | None = None,
    ) -> dict[str, Any]:
        allowed_ops = {">", ">=", "<", "<=", "="}
        if operator not in allowed_ops:
            raise ValueError(f"Unsupported operator: {operator}. Allowed: {sorted(allowed_ops)}")
        sql = (
            f"SELECT COUNT(DISTINCT patient_id) FROM observations "
            f"WHERE code = ? AND value_numeric IS NOT NULL AND value_numeric {operator} ?"
        )
        params: list[Any] = [loinc_code.strip(), float(threshold)]
        if unit:
            sql += " AND unit = ?"
            params.append(unit.strip())
        with self._connect() as conn:
            cnt = int(conn.execute(sql, params).fetchone()[0])
        self._enforce_threshold(cnt)
        return {
            "loinc_code": loinc_code.strip(),
            "operator": operator,
            "threshold": threshold,
            "unit": unit,
            "patient_count": cnt,
        }

    def top_conditions(self, limit: int = 15) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT code, description, COUNT(DISTINCT patient_id) AS patient_count
                FROM conditions
                GROUP BY code, description
                HAVING COUNT(DISTINCT patient_id) >= ?
                ORDER BY patient_count DESC
                LIMIT ?;
                """,
                (self.min_cell_size, int(limit)),
            ).fetchall()
        return [dict(r) for r in rows]

    def top_drugs(self, limit: int = 15) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT generic_name, COUNT(DISTINCT patient_id) AS patient_count
                FROM medications
                GROUP BY generic_name
                HAVING COUNT(DISTINCT patient_id) >= ?
                ORDER BY patient_count DESC
                LIMIT ?;
                """,
                (self.min_cell_size, int(limit)),
            ).fetchall()
        return [dict(r) for r in rows]

    def quarantine_summary(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT source_file, rule_code, reason, COUNT(*) AS rejected_rows
                FROM quarantine_log
                GROUP BY source_file, rule_code, reason
                ORDER BY source_file, rejected_rows DESC;
                """
            ).fetchall()
        return [dict(r) for r in rows]

    def rule_impact_summary(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT source_file, rule_name, rows_affected
                FROM rule_impact_summary
                ORDER BY source_file, rows_affected DESC;
                """
            ).fetchall()
        return [dict(r) for r in rows]

    def count_cohort(
        self,
        snomed_code: str = DIABETES_SNOMED_CODE,
        generic_drug: str = METFORMIN_GENERIC_NAME,
        loinc_code: str = HBA1C_LOINC_CODE,
        lab_operator: str = ">",
        lab_threshold: float = 5.7,
        lab_unit: str = HBA1C_CANONICAL_UNIT,
        min_age: int = 18,
        max_age: int | None = None,
        strictly_after_rx: bool = True,
        drug_match_mode: str = "exact",
    ) -> dict[str, Any]:
        """Parameterized cohort query reusable across FastAPI, Streamlit, and live-call rounds.

        Validates all parameters centrally so no caller (UI or API) can bypass bounds or privacy rules.
        """
        allowed_ops = {">", ">=", "<", "<=", "="}
        if lab_operator not in allowed_ops:
            raise ValueError(f"Unsupported lab_operator: {lab_operator}. Allowed: {sorted(allowed_ops)}")
        if drug_match_mode not in {"exact", "contains"}:
            raise ValueError("drug_match_mode must be 'exact' or 'contains'.")
        if not (0 <= int(min_age) <= 120):
            raise ValueError("min_age must be between 0 and 120.")
        if max_age is not None:
            if not (0 <= int(max_age) <= 120):
                raise ValueError("max_age must be between 0 and 120.")
            if int(max_age) < int(min_age):
                raise ValueError("max_age must be greater than or equal to min_age.")
        if not snomed_code.strip() or not generic_drug.strip() or not loinc_code.strip():
            raise ValueError("snomed_code, generic_drug, and loinc_code must be non-empty.")

        drug_clean = generic_drug.strip().lower()
        drug_where = "generic_name = ?" if drug_match_mode == "exact" else "generic_name LIKE ?"
        drug_param = drug_clean if drug_match_mode == "exact" else f"%{drug_clean}%"

        age_expr = (
            "CAST(substr(r.rx_date, 1, 4) AS INTEGER) "
            "- CAST(substr(p.birth_date, 1, 4) AS INTEGER) "
            "- CASE WHEN substr(r.rx_date, 6, 5) < substr(p.birth_date, 6, 5) THEN 1 ELSE 0 END"
        )
        age_clause = f"({age_expr}) >= ?"
        age_params: list[Any] = [int(min_age)]
        if max_age is not None:
            age_clause += f" AND ({age_expr}) <= ?"
            age_params.append(int(max_age))

        unit_clause = ""
        lab_params: list[Any] = [loinc_code.strip()]
        if lab_unit and lab_unit.strip():
            unit_clause = "AND o.unit = ?"
            lab_params.append(lab_unit.strip())
        lab_params.append(float(lab_threshold))

        cmp_op = ">" if strictly_after_rx else ">="
        sql = f"""
        WITH cond_pts AS (
            SELECT DISTINCT patient_id FROM conditions WHERE code = ?
        ),
        first_rx AS (
            SELECT patient_id, MIN(start_date) AS rx_date
            FROM medications
            WHERE {drug_where} AND start_date IS NOT NULL
            GROUP BY patient_id
        ),
        eligible AS (
            SELECT p.patient_id, r.rx_date
            FROM patients p
            JOIN cond_pts c ON c.patient_id = p.patient_id
            JOIN first_rx r ON r.patient_id = p.patient_id
            WHERE p.birth_date IS NOT NULL
              AND {age_clause}
        )
        SELECT COUNT(DISTINCT e.patient_id)
        FROM eligible e
        JOIN observations o ON o.patient_id = e.patient_id
        WHERE o.code = ?
          {unit_clause}
          AND o.value_numeric IS NOT NULL
          AND o.value_numeric {lab_operator} ?
          AND o.obs_date {cmp_op} e.rx_date;
        """
        params: list[Any] = [snomed_code.strip(), drug_param, *age_params, *lab_params]
        with self._connect() as conn:
            cnt = int(conn.execute(sql, params).fetchone()[0])
        self._enforce_threshold(cnt)
        return {
            "snomed_code": snomed_code.strip(),
            "generic_drug": drug_clean,
            "drug_match_mode": drug_match_mode,
            "loinc_code": loinc_code.strip(),
            "lab_operator": lab_operator,
            "lab_unit": lab_unit.strip() if lab_unit else None,
            "lab_threshold": lab_threshold,
            "min_age": int(min_age),
            "max_age": int(max_age) if max_age is not None else None,
            "strictly_after_rx": strictly_after_rx,
            "patient_count": cnt,
        }

    def demonstrate_differencing_risk(self) -> dict[str, Any]:
        """Educational proof of why single-query n>=10 suppression alone cannot stop
        multi-query differencing attacks (explained in the 1-page report).
        Does NOT expose any individual record.
        """
        with self._connect() as conn:
            total = int(conn.execute("SELECT COUNT(*) FROM patients;").fetchone()[0])
            t2d = int(
                conn.execute(
                    "SELECT COUNT(DISTINCT patient_id) FROM conditions WHERE code = ?;",
                    (DIABETES_SNOMED_CODE,),
                ).fetchone()[0]
            )
        return {
            "concept": "Differencing Attack (Multi-Query Subtraction)",
            "example": (
                "If Query A returns count(cohort) = 100 and Query B returns count(cohort AND NOT X) = 99, "
                "both pass the n >= 10 threshold independently, yet A - B = 1 reveals that exactly one "
                "person has attribute X."
            ),
            "dataset_total_patients": total,
            "dataset_t2d_patients": t2d,
            "recommended_defenses": [
                "Query-audit logging & per-researcher anomaly alerts on near-identical cohorts",
                "Minimum cohort delta checks (refuse overlapping queries whose symmetric difference < 10)",
                "Rounded / bucketed counts (e.g., nearest 5) for public exploration",
                "Formal (epsilon, delta)-Differential Privacy (Laplace/Gaussian noise + cumulative privacy budget)",
            ],
        }
