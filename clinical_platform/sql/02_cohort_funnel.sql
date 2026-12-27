-- Auditable step-by-step cohort funnel for the challenge research question.
-- Every count is strictly aggregate (no patient-level rows returned).

WITH t2d AS (
    SELECT DISTINCT patient_id FROM conditions WHERE code = '44054006'
),
met AS (
    SELECT patient_id, MIN(start_date) AS first_met_date
    FROM medications
    WHERE generic_name = 'metformin' AND start_date IS NOT NULL
    GROUP BY patient_id
),
t2d_and_met AS (
    SELECT p.patient_id, p.birth_date, m.first_met_date
    FROM patients p
    JOIN t2d ON t2d.patient_id = p.patient_id
    JOIN met m ON m.patient_id = p.patient_id
),
adults AS (
    SELECT patient_id, first_met_date
    FROM t2d_and_met
    WHERE birth_date IS NOT NULL
      AND (
          CAST(substr(first_met_date, 1, 4) AS INTEGER)
          - CAST(substr(birth_date, 1, 4) AS INTEGER)
          - CASE
              WHEN substr(first_met_date, 6, 5) < substr(birth_date, 6, 5)
              THEN 1 ELSE 0
            END
      ) >= 18
),
any_hba1c_after AS (
    SELECT DISTINCT a.patient_id
    FROM adults a
    JOIN observations o ON o.patient_id = a.patient_id
    WHERE o.code = '4548-4' AND o.unit = '%' AND o.value_numeric IS NOT NULL
      AND o.obs_date > a.first_met_date
),
high_hba1c_after AS (
    SELECT DISTINCT a.patient_id
    FROM adults a
    JOIN observations o ON o.patient_id = a.patient_id
    WHERE o.code = '4548-4' AND o.unit = '%' AND o.value_numeric > 5.7
      AND o.obs_date > a.first_met_date
)
SELECT 1 AS step_order, 'All valid de-identified patients' AS step_name, COUNT(*) AS patient_count FROM patients
UNION ALL
SELECT 2, 'Patients with Type 2 Diabetes (SNOMED 44054006)', COUNT(*) FROM t2d
UNION ALL
SELECT 3, 'Patients with any metformin prescription', COUNT(*) FROM met
UNION ALL
SELECT 4, 'T2D AND metformin', COUNT(*) FROM t2d_and_met
UNION ALL
SELECT 5, 'T2D AND metformin AND age >= 18 at first START', COUNT(*) FROM adults
UNION ALL
SELECT 6, 'Above + any HbA1c (%) on a strictly later day', COUNT(*) FROM any_hba1c_after
UNION ALL
SELECT 7, 'Above + HbA1c > 5.7% on a strictly later day (ANSWER)', COUNT(*) FROM high_hba1c_after
ORDER BY step_order;
