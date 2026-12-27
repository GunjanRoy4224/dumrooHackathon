-- Exact Challenge Research Question:
-- How many patients aged 18 or over when they started metformin, with type 2 diabetes
-- (SNOMED 44054006, 'Diabetes', any date), had at least one HbA1c (LOINC 4548-4, in %)
-- strictly above 5.7% on a LATER calendar day than their earliest metformin START date?
--
-- Runs directly against clinical_clean.db (SQLite) using calendar dates as written
-- (shifted consistently per patient when date_shift is enabled — answer is invariant).

WITH t2d_patients AS (
    SELECT DISTINCT patient_id
    FROM conditions
    WHERE code = '44054006'
),
first_metformin AS (
    SELECT
        patient_id,
        MIN(start_date) AS first_metformin_date
    FROM medications
    WHERE generic_name = 'metformin'
      AND start_date IS NOT NULL
    GROUP BY patient_id
),
eligible_adults AS (
    SELECT
        p.patient_id,
        m.first_metformin_date
    FROM patients p
    JOIN t2d_patients t ON t.patient_id = p.patient_id
    JOIN first_metformin m ON m.patient_id = p.patient_id
    WHERE p.birth_date IS NOT NULL
      -- Exact calendar-date age >= 18 on first metformin date
      AND (
          CAST(substr(m.first_metformin_date, 1, 4) AS INTEGER)
          - CAST(substr(p.birth_date, 1, 4) AS INTEGER)
          - CASE
              WHEN substr(m.first_metformin_date, 6, 5) < substr(p.birth_date, 6, 5)
              THEN 1 ELSE 0
            END
      ) >= 18
),
high_hba1c_after AS (
    SELECT DISTINCT e.patient_id
    FROM eligible_adults e
    JOIN observations o ON o.patient_id = e.patient_id
    WHERE o.code = '4548-4'
      AND o.unit = '%'
      AND o.value_numeric > 5.7
      AND o.obs_date > e.first_metformin_date
)
SELECT COUNT(*) AS qualifying_patient_count
FROM high_hba1c_after;
