# Mini Clinical Data Platform

A clean, offline, privacy-safe pipeline that turns raw synthetic hospital CSV files into a normalized database that researchers can query safely. Built for **Dumroo Hackathon 2026 — Problem 3 (Healthcare)**.

## Key Features
- **One-Command Pipeline (`polars` + `sqlite3` + `parquet`):** Reads all four CSVs as plain text (`infer_schema=False`), rejects empty/missing-header files clearly, and isolates broken CSV rows into `quarantine_log` instead of crashing.
- **Strict Cleaning & Normalization:** Validates full date/timestamp strings (keeps exact `YYYY-MM-DD` calendar dates, no timezone shift), cleans generic drug names offline, converts known alternate lab units (e.g., HbA1c `mmol/mol` → `%`), removes exact duplicate rows, and keeps blank `STOP` dates as ongoing records.
- **Zero Silent Drops:** Every rejected or removed row is saved in `quarantine_log` with source file, row number, rule code, and a privacy-safe reason.
- **Atomic Safe Writes:** Builds `clinical_clean.db` in a temporary file, runs `PRAGMA integrity_check` + row-count verification, then swaps it in with `os.replace()` so a crash never damages an earlier database.
- **Privacy & Bonuses:**
  - Replaces names, addresses, SSNs, passports, driver’s licenses, ZIP codes, coordinates, and raw IDs with stable **HMAC-SHA256** made-up IDs.
  - **Leap-Year-Safe Date Shifting (Bonus):** Shifts each patient’s dates by the same random amount (`-365` to `-30` days) across all four files and proves the research answer does not change.
  - **PHI Leak Scanner (Bonus):** Automatically scans every CSV, JSON, and Parquet output (including `quarantine_log`) to confirm zero original identifying details leaked.
- **Hardened Query API (`fastapi`) & Explorer (`streamlit`):** Both share `ClinicalQueryEngine`, which refuses counts from 1 to 9 (`HTTP 403`), supports `min_age`/`max_age` and combo drug matching (`exact`/`contains`), rejects unknown parameters (`HTTP 400`), and blocks oversized URLs (`> 1024 B` → `HTTP 414`) and bodies (`> 64 KB` → `HTTP 413`).

## Project Docs
- [ONE_PAGE_REPORT.md](ONE_PAGE_REPORT.md) — Plain-English summary, verified results, limits, and honest AI log.
- [CHANGELOG.md](CHANGELOG.md) — Full history of audit fixes (`v1.1.0`).

## Expected Input Folder Layout
Raw data is **never** uploaded to GitHub. Pass any folder containing these four CSV files:
- `patients.csv`
- `conditions.csv`
- `medications.csv`
- `observations.csv`

## Setup & One-Command Run
```bash
# 1. Install dependencies
pip install -r requirements.txt

# 2. (Optional) Inspect raw CSV quirks before running
python -m clinical_platform profile --input /path/to/coherent-clinical-data-csv

# 3. Run the full pipeline on any folder with the 4-CSV layout
python -m clinical_platform run --input /path/to/coherent-clinical-data-csv --out output

#    Optional: reuse the same salt file across different folders for matching made-up IDs
#    python -m clinical_platform run --input /path/to/other-folder --out other_out --salt-file .my_salt
```

## Testing & Verification
```bash
# Run the 6 adversarial bad-input & invariance tests
python -m clinical_platform bad-inputs

# Run all 30 automated unit & integration tests
python -m pytest tests -p no:dash -p no:anyio -v

# Generate a separate synthetic folder and run cold (proves zero hardcoding)
python -m clinical_platform generate-test-data --out synthetic_data
python -m clinical_platform run --input synthetic_data --out synthetic_out
```

## Run the Query API & Dashboard
```bash
# Start aggregate-only FastAPI server (interactive docs at http://127.0.0.1:8000/docs)
python -m clinical_platform serve --db output/clinical_clean.db --port 8000

# Start Streamlit dashboard (opens at http://127.0.0.1:8501)
streamlit run clinical_platform/dashboard.py
```

## Query API Endpoints
| Endpoint | Purpose | Protection |
|---|---|---|
| `GET /health` | Server & DB status | Rejects unknown params (`400`) |
| `GET /summary` | Pipeline metrics JSON | Aggregates only |
| `GET /research-question` | Primary cohort answer | `n >= 10` (`403`) |
| `GET /cohort-funnel` | 7-step funnel | Suppresses `< 10` per step |
| `GET /query/diagnosis?snomed_code=...` | Count by SNOMED code | `max_length=64`, `n >= 10` |
| `GET /query/drug?generic_name=...` | Count by generic drug | `max_length=128`, `n >= 10` |
| `GET /query/lab?loinc_code=...&operator=...&threshold=...&unit=...` | Count by lab result | Allow-listed operator, `n >= 10` |
| `GET /query/cohort?...` | Combined query (`snomed_code`, `generic_drug`, `drug_match_mode`, `loinc_code`, `lab_operator`, `lab_threshold`, `lab_unit`, `min_age`, `max_age`, `strictly_after_rx`) | Rejects unknown params (`400`), `max_age >= min_age`, `n >= 10` |
| `GET /audit/quarantine` | Rejected-row summary | Privacy-safe aggregates |
| `GET /audit/rules` | Rule-by-rule row impact | Counts only |
| `GET /privacy/differencing-note` | Differencing-attack policy | Totals only |

## Configuration
Copy `.env.example` to `.env` if you want custom defaults (never commit `.env` or `.clinical_salt`):
- `CLINICAL_PLATFORM_SALT`: Optional HMAC salt for identical IDs across separate output folders. If unset, an ignored `output/.clinical_salt` file is generated once and reused on repeat runs.
- `CLINICAL_DB_PATH`: Default SQLite path for FastAPI (`output/clinical_clean.db`).
- `CLINICAL_OUTPUT_DIR`: Default output folder for Streamlit (`output`).

## Known Limitations
- Multi-query differencing attacks are documented as policy in [ONE_PAGE_REPORT.md](ONE_PAGE_REPORT.md) rather than blocked with a differential-privacy budget (allowed by the hackathon brief).
- The PHI leak scanner checks CSV, JSON, and Parquet outputs directly rather than raw SQLite binary bytes (every SQLite table has an identical scanned Parquet copy).
- Drug normalization runs offline without live RxNav API calls so hidden-folder runs never fail due to internet limits.
- `uvicorn` runs with `access_log=False` to prevent long-URL log flooding on piped stdout streams.

## Data Attribution
Built for the **Coherent Data Set** (MITRE, CC BY 4.0) containing synthetic `patients.csv`, `conditions.csv`, `medications.csv`, and `observations.csv`. No real patient data is used.
