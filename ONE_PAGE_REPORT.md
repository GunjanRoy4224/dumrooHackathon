# Mini Clinical Data Platform — One-Page Report

## What We Built
We built a simple, offline tool that turns four messy synthetic hospital CSV files into one clean, private database that researchers can safely query. One command runs the whole process:

`python -m clinical_platform run --input <csv-folder> --out output`

It works on any folder with the same four-file layout (`patients.csv`, `conditions.csv`, `medications.csv`, `observations.csv`)—with no patient IDs, file paths, or answers hardcoded.

## How It Works
1. **Safe Loading & Error Tracking:** Reads all four CSV files as plain text so codes and dates are never misread. If a file is empty or missing a required column, it stops with a clear error. If a row is badly formatted (extra commas or broken quotes), it moves that row into `quarantine_log` instead of crashing or silently dropping it. Every removed row has a reason code and zero private details.
2. **Data Cleaning Rules:**
   - **Dates:** Keeps the exact calendar date written in the file (`YYYY-MM-DD`) without timezone shifts. Rejects trailing garbage (like `2020-01-01NOTADATE`), impossible dates (like `2021-02-30`), invalid clock times, and impossible date orders (`stop < start`, `death < birth`, `event < birth`). Blank `STOP` dates are kept as ongoing conditions/medications.
   - **Drug Names:** Uses an offline dictionary and parsing rules to convert brand names, doses, and salts into clean generic names (for example, `24 HR Metformin hydrochloride 500 MG...` → `metformin`, `Verzenio` → `abemaciclib`).
   - **Lab Units:** Converts known alternate units (such as HbA1c `mmol/mol` → `%`) and quarantines incompatible or impossible values. Survey text rows and blank-`ENCOUNTER` quality-of-life rows are kept and counted.
   - **Duplicates & Unknown Patients:** Removes exact duplicate rows (and logs them) and quarantines records whose `PATIENT` ID is missing from `patients.csv`.
3. **Privacy & Safety:**
   - Removes names, addresses, SSNs, passports, driver’s licenses, ZIP codes, coordinates, and raw IDs. Replaces each patient ID with a stable made-up ID using HMAC-SHA256. The secret salt comes from `CLINICAL_PLATFORM_SALT`, `--salt-file`, or a local gitignored `output/.clinical_salt` file.
   - **Aggregate Query API & Dashboard:** Returns counts only—never individual records. Refuses any count from 1 to 9 (`HTTP 403`). Also rejects oversized URLs (`HTTP 414`), oversized bodies (`HTTP 413`), and unknown parameters (`HTTP 400`).
4. **Two Optional Bonuses:**
   - **Date Shifting:** Shifts every patient’s dates by the same random amount (`-365` to `-30` days) across all four files. Includes a leap-year boundary check so birthdays near Feb 29 cannot flip age from 17 to 18, and stops with an error if the answer ever changes.
   - **Automatic Leak Scanner:** Checks every output file (CSV, JSON, and Parquet, including `quarantine_log`) to prove zero original names, addresses, SSNs, or raw IDs leaked.

## Results on the Coherent Data Set (1,891,032 Rows)
- **Research Question:** How many patients aged 18 or older when they started metformin, with type 2 diabetes (`SNOMED 44054006`), had at least one HbA1c (`LOINC 4548-4`, in `%`) above `5.7%` on a later calendar day?
- **Answer:** **`66` patients** *(exact match between Polars and SQLite SQL; same before and after date shifting).*
  - *Check why strict rules matter:* counting same-day tests (`>=`) wrongly gives `70`; counting exactly `5.7%` wrongly gives `68`.
- **Step-by-Step Funnel:** `3,539` valid patients → `382` diabetes → `215` metformin → `215` both → `215` age ≥ 18 → `206` HbA1c on a later day → **`66` HbA1c > 5.7% on a later day**.
- **Row Totals (`1,319` quarantined, `0` silent loss):**
  - `patients.csv`: `3,539 → 3,539` (`2,000` alive with blank `DEATHDATE`).
  - `conditions.csv`: `35,874 → 35,874` (`22,007` blank `STOP` kept as active).
  - `medications.csv`: `371,210 → 371,140` (`70` quarantined for `stop_before_start`; `11,819` blank `STOP` kept as active).
  - `observations.csv`: `1,480,409 → 1,479,160` (`1,249` duplicate rows quarantined, including 1 duplicate HbA1c; `69,531` blank-`ENCOUNTER` QOL rows, `51,831` blank units, and `108,308` text values kept).
- **Checks:** ETL ran in **`10.34s`**. Automated tests: **`30/30` passed** (`100/100` leap-year salt checks). Bad-input tests: **`6/6` passed** (wrong lab unit, impossible/future dates, orphan patient ID, duplicate row, rare query `<10`, date-shift check). PHI leak scan: **`0` leaks**.

## How We Would Stop Multi-Query Differencing Attacks
Blocking counts under 10 stops direct lookups (for example, rare SNOMED `11218009` with `n=1` returns `HTTP 403`). However, a user can still subtract two safe queries: `all diabetes (382)` minus `diabetes without 11218009 (381)` reveals `1` person. In a real hospital system, we would add: (1) per-user query logs and alerts for nearly identical queries, (2) blocking overlapping queries whose difference is under 10, (3) rounding counts (e.g., nearest 5), and (4) differential privacy with noise and a query budget.

## Limits & What We Left Out (and Why)
- **No differential privacy noise or user login:** Not required for the prototype, and adding noise would hide exact counts needed to check correctness.
- **No live internet drug-lookup API:** Keeping normalization offline ensures the pipeline works fast and reliably on hidden folders with no internet.
- **Combo drugs:** Cohort queries match exact generic names by default (e.g., `metformin`). Use `drug_match_mode=contains` to include multi-drug pills (e.g., `sitagliptin / metformin`).
- **Known limits:** The leak scanner checks Parquet/CSV/JSON outputs, not raw SQLite binary bytes directly (though every table in SQLite has an identical scanned Parquet copy). The Streamlit UI compiles cleanly; please run a quick manual click-through during your demo.

## AI Log (What We Used AI For & What We Fixed)
- **Used AI for:** Writing initial Polars ETL code, drug/unit rules, FastAPI routes, Streamlit dashboard, and automated tests.
- **What AI got wrong & what we fixed:**
  1. **Leap-year date-shifting bug:** AI’s first boundary check only searched ±29 days, so `19/20` random test salts flipped a synthetic patient’s age from 17 to 18. We widened the search across the whole shift window, added a 4-year cycle fallback, and added a strict failure check—now **`100/100`** pass.
  2. **Loose date parsing:** Slicing the first 10 characters let `"2020-01-01NOTADATE"` pass. Replaced with a strict full-string regex.
  3. **Polars blank values:** AI assumed empty CSV cells were `""`, but Polars read them as `null`. Added `.fill_null("")` so ongoing prescriptions and QOL rows are handled correctly.
  4. **Drug-name cleanup bugs:** Auditing all 164 real medications caught slashes in `MG/ML`, `NDA` prefixes, stripped names (`sodium chloride`), a `hydrocholoride` typo, and brand names (`Verzenio`, `Yaz`). All fixed.
  5. **Crash, safety & speed bugs:** Added fallback parsing for broken CSV rows, atomic temp-file DB swaps (`os.replace`), stable `.clinical_salt` IDs, `400` errors on unknown API params, `414` limits (plus disabling unbounded access logs after a 10,000-char URL stalled a pipe buffer), faster Rust Aho-Corasick leak scanning, and proper SQLite connection closing on Windows.
