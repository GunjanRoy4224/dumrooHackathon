-- Live-Call Ready Templates (for the 15-minute final round!)
-- Always wrap final outputs with small-cell suppression (n >= 10) before sharing.

-- Template 1: Top 15 conditions by unique patient count
SELECT code, description, COUNT(DISTINCT patient_id) AS n_patients
FROM conditions
GROUP BY code, description
HAVING COUNT(DISTINCT patient_id) >= 10
ORDER BY n_patients DESC
LIMIT 15;

-- Template 2: Top 15 generic medications by unique patient count
SELECT generic_name, COUNT(DISTINCT patient_id) AS n_patients, COUNT(*) AS n_rows
FROM medications
GROUP BY generic_name
HAVING COUNT(DISTINCT patient_id) >= 10
ORDER BY n_patients DESC
LIMIT 15;

-- Template 3: Patients with active chronic medication (STOP is NULL)
SELECT generic_name, COUNT(DISTINCT patient_id) AS active_patients
FROM medications
WHERE stop_date IS NULL
GROUP BY generic_name
HAVING COUNT(DISTINCT patient_id) >= 10
ORDER BY active_patients DESC
LIMIT 15;

-- Template 4: HbA1c distribution buckets (last recorded value per patient)
WITH latest_hba1c AS (
    SELECT patient_id, value_numeric,
           ROW_NUMBER() OVER (PARTITION BY patient_id ORDER BY obs_date DESC, source_row DESC) AS rn
    FROM observations
    WHERE code = '4548-4' AND unit = '%' AND value_numeric IS NOT NULL
)
SELECT
    CASE
        WHEN value_numeric < 5.7 THEN '< 5.7% (Normal)'
        WHEN value_numeric <= 6.4 THEN '5.7-6.4% (Prediabetes)'
        ELSE '>= 6.5% (Diabetes Range)'
    END AS hba1c_band,
    COUNT(*) AS n_patients
FROM latest_hba1c
WHERE rn = 1
GROUP BY hba1c_band
HAVING COUNT(*) >= 10;

-- Template 5: Patients with Condition A who started Drug B and had Lab C above threshold X
-- Replace the literal parameters below during the live call.
SELECT COUNT(DISTINCT o.patient_id) AS n_patients
FROM (SELECT DISTINCT patient_id FROM conditions WHERE code = '44054006') c
JOIN (
    SELECT patient_id, MIN(start_date) AS first_rx
    FROM medications WHERE generic_name = 'lisinopril'
    GROUP BY patient_id
) m ON m.patient_id = c.patient_id
JOIN observations o ON o.patient_id = c.patient_id
WHERE o.code = '2339-0' AND o.unit = 'mg/dL' AND o.value_numeric > 126
  AND o.obs_date > m.first_rx;
