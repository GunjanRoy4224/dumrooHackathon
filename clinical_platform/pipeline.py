"""Core privacy-preserving clinical ETL pipeline (Polars + SQLite + Parquet).

Hardened guarantees:
- Loads all 4 CSVs strictly as UTF-8 strings (`infer_schema=False`).
- Validates non-empty files and required header columns explicitly (fail fast).
- On malformed CSV lines (extra commas, broken quotes), falls back to row-level
  Python `csv.reader` recovery, quarantining bad lines with PHI-free reasons.
- Strictly validates full date/timestamp strings (rejects trailing garbage like
  `2020-01-01NOTADATE`, impossible Gregorian dates, invalid clock times).
- Preserves calendar dates literally as written (`YYYY-MM-DD`, no UTC conversion).
- Offline generic drug normalization + canonical lab unit harmonization.
- Deterministic salt management (env var -> salt file -> local gitignored `.clinical_salt`).
- Mathematically verified leap-year-safe per-patient date shifting (raises explicit
  `DateShiftInvarianceError` if invariance cannot be guaranteed).
- Atomic SQLite & Parquet writes via same-filesystem temp file + `PRAGMA integrity_check`
  + `os.replace()` so failed runs never destroy a previously valid database.
"""

from __future__ import annotations

import csv
import json
import os
import re
import sqlite3
import time
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import polars as pl

from .config import (
    DIABETES_SNOMED_CODE,
    HBA1C_CANONICAL_UNIT,
    HBA1C_LOINC_CODE,
    METFORMIN_GENERIC_NAME,
    REQUIRED_COLUMNS,
    REQUIRED_FILES,
    PipelineConfig,
)
from .drug_normalizer import normalize_generic_drug
from .privacy import compute_date_shift_days, make_pseudo_id, scan_for_phi_leaks
from .unit_normalizer import normalize_lab_observation

# Strict full-string regex: YYYY-MM-DD or YYYY-MM-DD[T ]HH:MM:SS(.frac)?(Z|±HH:MM)?
# Rejects trailing garbage (e.g. "2020-01-01NOTADATE") and invalid clock hours/mins/secs.
STRICT_DATE_OR_TS_PATTERN = (
    r"^\d{4}-\d{2}-\d{2}"
    r"(?:[T ](?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d(?:\.\d+)?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)?)?$"
)
_STRICT_DATE_RE = re.compile(STRICT_DATE_OR_TS_PATTERN)

# Controlled numeric LOINCs where non-numeric text values are rejected/flagged rather than kept silently
CONTROLLED_NUMERIC_LOINCS = frozenset({"4548-4", "2339-0", "2345-7", "8310-5", "29463-7", "8302-2"})

EXPECTED_DB_TABLES = (
    "patients",
    "conditions",
    "medications",
    "observations",
    "quarantine_log",
    "rule_impact_summary",
    "pipeline_metadata",
)


class DateShiftInvarianceError(RuntimeError):
    """Raised when date shifting cannot preserve the primary research answer identically."""


def _validate_iso_date(raw: str | None, min_year: int, max_year: int) -> tuple[date | None, str | None]:
    """Validate full date/timestamp string and return calendar date verbatim (no timezone shift)."""
    if raw is None:
        return None, None
    s = str(raw).strip()
    if s == "":
        return None, None
    if not _STRICT_DATE_RE.match(s):
        return None, "invalid_date_format"
    prefix = s[:10]
    try:
        d = date.fromisoformat(prefix)
    except ValueError:
        return None, "impossible_calendar_date"
    if d.year < min_year or d.year > max_year:
        return None, f"out_of_range_year:{d.year}"
    return d, None


def _shift_iso(date_str: str | None, shift_days: int) -> str | None:
    if not date_str:
        return None
    d = date.fromisoformat(date_str)
    return (d + timedelta(days=shift_days)).isoformat()


def _age_on_date(birth: str, event: str) -> int:
    by, bm, bd = int(birth[:4]), int(birth[5:7]), int(birth[8:10])
    ey, em, ed = int(event[:4]), int(event[5:7]), int(event[8:10])
    return ey - by - ((em, ed) < (bm, bd))


def _choose_invariant_shift_days(
    birth_str: str,
    first_met_str: str,
    base_shift: int,
    min_days: int,
    max_days: int,
    min_valid_year: int,
) -> int:
    """Find a single per-patient integer day offset preserving exact (age >= 18) calendar status.

    Strategy:
      1. Try deterministic `base_shift` in `[min_days, max_days]`.
      2. If `base_shift` crosses a leap-year boundary asymmetrically and flips `(age >= 18)`,
         search outward across the ENTIRE `[min_days, max_days]` window (not just ±29 days!).
      3. If no offset in `[min_days, max_days]` works, try exact 4-year Gregorian cycle
         multiples (`-1461 * k`), which preserve exact `MM-DD` for non-century years 1901-2099.
      4. If invariance still cannot be guaranteed, raise `DateShiftInvarianceError` explicitly.
    """
    unshifted_adult = _age_on_date(birth_str, first_met_str) >= 18
    birth_year = int(birth_str[:4])

    def _preserves(offset: int) -> bool:
        try:
            sb = _shift_iso(birth_str, offset)
            sm = _shift_iso(first_met_str, offset)
        except (ValueError, OverflowError):
            return False
        if sb is None or sm is None or int(sb[:4]) < min_valid_year - 10:
            return False
        return (_age_on_date(sb, sm) >= 18) == unshifted_adult

    if _preserves(base_shift):
        return base_shift

    # Search full [min_days, max_days] outward from base_shift
    max_span = max(base_shift - min_days, max_days - base_shift)
    for delta in range(1, max_span + 1):
        for cand in (base_shift - delta, base_shift + delta):
            if min_days <= cand <= max_days and _preserves(cand):
                return cand

    # Fallback: exact 4-year Gregorian cycle multiple (-1461 days) preserves MM-DD in 1901-2099
    if birth_year >= 1906:
        for k in (1, 2):
            cand = -1461 * k
            if _preserves(cand):
                return cand

    raise DateShiftInvarianceError(
        "Unable to find a leap-year-safe date shift preserving exact age>=18 calendar boundary."
    )


def _compute_research_answer_from_dfs(
    patients_df: pl.DataFrame,
    conditions_df: pl.DataFrame,
    medications_df: pl.DataFrame,
    observations_df: pl.DataFrame,
) -> dict[str, int]:
    """Compute the exact research-question funnel purely from clean DataFrames."""
    total_patients = patients_df.height

    t2d_ids = (
        conditions_df.filter(pl.col("code") == DIABETES_SNOMED_CODE)
        .select("patient_id")
        .unique()
    )
    met_first = (
        medications_df.filter(
            (pl.col("generic_name") == METFORMIN_GENERIC_NAME)
            & pl.col("start_date").is_not_null()
        )
        .group_by("patient_id")
        .agg(pl.col("start_date").min().alias("first_met_date"))
    )

    t2d_and_met = (
        patients_df.select(["patient_id", "birth_date"])
        .join(t2d_ids, on="patient_id", how="inner")
        .join(met_first, on="patient_id", how="inner")
    )

    adults_expr = (
        pl.col("first_met_date").str.slice(0, 4).cast(pl.Int32)
        - pl.col("birth_date").str.slice(0, 4).cast(pl.Int32)
        - pl.when(
            pl.col("first_met_date").str.slice(5, 5)
            < pl.col("birth_date").str.slice(5, 5)
        )
        .then(1)
        .otherwise(0)
    )
    adults = t2d_and_met.filter(
        pl.col("birth_date").is_not_null() & (adults_expr >= 18)
    ).select(["patient_id", "first_met_date"])

    obs_after = (
        observations_df.filter(
            (pl.col("code") == HBA1C_LOINC_CODE)
            & (pl.col("unit") == HBA1C_CANONICAL_UNIT)
            & pl.col("value_numeric").is_not_null()
        )
        .join(adults, on="patient_id", how="inner")
        .filter(pl.col("obs_date") > pl.col("first_met_date"))
    )

    any_hba1c_after = obs_after.select("patient_id").n_unique()
    high_hba1c_after = (
        obs_after.filter(pl.col("value_numeric") > 5.7)
        .select("patient_id")
        .n_unique()
    )

    return {
        "total_valid_patients": total_patients,
        "t2d_patients": t2d_ids.height,
        "metformin_patients": met_first.height,
        "t2d_and_metformin": t2d_and_met.height,
        "t2d_metformin_age_ge_18": adults.height,
        "any_hba1c_after_first_met": any_hba1c_after,
        "hba1c_gt_5_7_after_first_met": high_hba1c_after,
    }


def _strip_all_strings(df: pl.DataFrame) -> pl.DataFrame:
    return df.with_columns(
        [pl.col(c).str.strip_chars().fill_null("").alias(c) for c in df.columns]
    )


def _ingest_csv_safe(
    path: Path,
    source_file: str,
) -> tuple[pl.DataFrame, int, list[tuple[int, str, str, str, str]]]:
    """Read CSV strictly as UTF-8 strings with schema validation & malformed-row quarantine.

    Returns:
      (dataframe_with__source_row_col, total_raw_data_rows, malformed_quarantine_tuples)
    Raises:
      ValueError on 0-byte files, unreadable/binary corruption, or missing required columns.
    """
    if path.stat().st_size == 0:
        raise ValueError(f"{source_file} is empty (0 bytes).")

    required_cols = REQUIRED_COLUMNS[source_file]
    malformed: list[tuple[int, str, str, str, str]] = []

    try:
        df = pl.read_csv(
            path,
            infer_schema=False,
            null_values=[],
            ignore_errors=False,
            truncate_ragged_lines=False,
        )
        missing = [c for c in required_cols if c not in df.columns]
        if missing:
            raise ValueError(
                f"{source_file} is missing required column(s): {', '.join(missing)}"
            )
        df = _strip_all_strings(df).with_row_index("_source_row", offset=1)
        return df, df.height, malformed
    except (pl.exceptions.NoDataError,) as exc:
        raise ValueError(f"{source_file} contains no readable CSV data: {exc}") from exc
    except (pl.exceptions.ComputeError, pl.exceptions.SchemaError, UnicodeDecodeError):
        # Fallback: line-by-line Python csv.reader isolating malformed rows into quarantine_log
        good_rows: list[list[str]] = []
        good_row_nums: list[int] = []
        try:
            raw_text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError(f"{source_file} is not valid UTF-8 CSV data: {exc}") from exc

        lines = raw_text.splitlines()
        if not lines:
            raise ValueError(f"{source_file} is empty (no header row).")

        # Parse header strictly
        try:
            header = next(csv.reader([lines[0]], strict=True))
        except (StopIteration, csv.Error) as exc:
            raise ValueError(f"{source_file} has an unreadable CSV header: {exc}") from exc

        header = [h.strip() for h in header]
        if len(header) < 2 or any("\x00" in h for h in header):
            raise ValueError(f"{source_file} header appears corrupted.")
        missing = [c for c in required_cols if c not in header]
        if missing:
            raise ValueError(
                f"{source_file} is missing required column(s): {', '.join(missing)}"
            )

        expected_n = len(header)
        total_raw = 0
        for row_num, line in enumerate(lines[1:], start=1):
            if line == "":
                continue
            total_raw += 1
            try:
                parsed = next(csv.reader([line], strict=True))
            except csv.Error:
                malformed.append(
                    (row_num, "UNKNOWN", "MALFORMED_CSV_ROW", "malformed_csv_quoting", f"unparseable_line_row={row_num}")
                )
                continue
            if len(parsed) != expected_n:
                malformed.append(
                    (
                        row_num,
                        "UNKNOWN",
                        "MALFORMED_CSV_ROW",
                        "wrong_field_count",
                        f"expected_cols={expected_n};got_cols={len(parsed)}",
                    )
                )
                continue
            good_rows.append([v.strip() for v in parsed])
            good_row_nums.append(row_num)

        schema = {col: pl.String for col in header}
        if good_rows:
            data_dict = {col: [r[i] for r in good_rows] for i, col in enumerate(header)}
            df = pl.DataFrame(data_dict, schema=schema).with_columns(
                pl.Series("_source_row", good_row_nums, dtype=pl.UInt32)
            )
        else:
            df = pl.DataFrame(schema={**schema, "_source_row": pl.UInt32})
        return df, total_raw, malformed


def _make_quarantine_df(
    source_file: str,
    rows: list[tuple[int, str, str, str, str]],
) -> pl.DataFrame:
    if not rows:
        return pl.DataFrame(
            schema={
                "source_file": pl.String,
                "source_row": pl.Int64,
                "pseudo_patient_id": pl.String,
                "rule_code": pl.String,
                "reason": pl.String,
                "detail": pl.String,
            }
        )
    return pl.DataFrame(
        {
            "source_file": [source_file] * len(rows),
            "source_row": [r[0] for r in rows],
            "pseudo_patient_id": [r[1] for r in rows],
            "rule_code": [r[2] for r in rows],
            "reason": [r[3] for r in rows],
            "detail": [r[4] for r in rows],
        },
        schema={
            "source_file": pl.String,
            "source_row": pl.Int64,
            "pseudo_patient_id": pl.String,
            "rule_code": pl.String,
            "reason": pl.String,
            "detail": pl.String,
        },
    )


def _atomic_write_parquet(df: pl.DataFrame, target_path: Path) -> None:
    tmp_path = target_path.with_name(f".{target_path.name}.{os.getpid()}.tmp")
    try:
        df.write_parquet(tmp_path)
        os.replace(tmp_path, target_path)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def _write_sqlite_store_atomic(
    db_path: Path,
    patients_df: pl.DataFrame,
    conditions_df: pl.DataFrame,
    medications_df: pl.DataFrame,
    observations_df: pl.DataFrame,
    quarantine_df: pl.DataFrame,
    rule_summary_df: pl.DataFrame,
    metadata: dict[str, Any],
) -> None:
    """Build SQLite DB in a same-filesystem temp file, verify integrity & counts, then atomically replace."""
    tmp_path = db_path.with_name(f".{db_path.name}.{os.getpid()}.tmp")
    if tmp_path.exists():
        tmp_path.unlink()

    expected_counts = {
        "patients": patients_df.height,
        "conditions": conditions_df.height,
        "medications": medications_df.height,
        "observations": observations_df.height,
        "quarantine_log": quarantine_df.height,
        "rule_impact_summary": rule_summary_df.height,
    }

    conn = sqlite3.connect(str(tmp_path))
    try:
        conn.execute("PRAGMA journal_mode = OFF;")
        conn.execute("PRAGMA synchronous = OFF;")
        conn.execute("PRAGMA temp_store = MEMORY;")

        def _bulk_load(name: str, df: pl.DataFrame) -> None:
            col_defs = []
            for col, dtype in zip(df.columns, df.dtypes):
                if dtype in (pl.Int8, pl.Int16, pl.Int32, pl.Int64, pl.UInt32, pl.UInt64):
                    sql_type = "INTEGER"
                elif dtype in (pl.Float32, pl.Float64):
                    sql_type = "REAL"
                else:
                    sql_type = "TEXT"
                col_defs.append(f'"{col}" {sql_type}')
            conn.execute(f'CREATE TABLE "{name}" ({", ".join(col_defs)});')
            if df.height > 0:
                placeholders = ", ".join(["?"] * len(df.columns))
                sql = f'INSERT INTO "{name}" VALUES ({placeholders});'
                chunk_size = 50_000
                for start in range(0, df.height, chunk_size):
                    chunk = df.slice(start, chunk_size)
                    conn.executemany(sql, chunk.iter_rows())

        _bulk_load("patients", patients_df)
        _bulk_load("conditions", conditions_df)
        _bulk_load("medications", medications_df)
        _bulk_load("observations", observations_df)
        _bulk_load("quarantine_log", quarantine_df)
        _bulk_load("rule_impact_summary", rule_summary_df)

        conn.execute("CREATE TABLE pipeline_metadata (key TEXT PRIMARY KEY, value TEXT);")
        conn.executemany(
            "INSERT INTO pipeline_metadata (key, value) VALUES (?, ?);",
            [(k, json.dumps(v)) for k, v in metadata.items()],
        )

        # Indexes tuned for clinical cohort queries & live-call questions
        conn.execute("CREATE INDEX idx_patients_id ON patients(patient_id);")
        conn.execute("CREATE INDEX idx_cond_code_pat ON conditions(code, patient_id);")
        conn.execute("CREATE INDEX idx_cond_pat ON conditions(patient_id);")
        conn.execute("CREATE INDEX idx_med_gen_pat ON medications(generic_name, patient_id, start_date);")
        conn.execute("CREATE INDEX idx_med_pat ON medications(patient_id);")
        conn.execute("CREATE INDEX idx_obs_code_pat ON observations(code, patient_id, obs_date);")
        conn.execute("CREATE INDEX idx_obs_pat ON observations(patient_id);")
        conn.execute("CREATE INDEX idx_quar_file_rule ON quarantine_log(source_file, rule_code);")
        conn.commit()

        # Verify SQLite integrity & exact table row counts before replacing old DB
        integrity = conn.execute("PRAGMA integrity_check;").fetchone()[0]
        if integrity != "ok":
            raise RuntimeError(f"SQLite integrity check failed: {integrity}")

        present_tables = {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table';").fetchall()
        }
        missing_tables = set(EXPECTED_DB_TABLES) - present_tables
        if missing_tables:
            raise RuntimeError(f"SQLite DB missing expected tables: {sorted(missing_tables)}")

        for tbl, exp in expected_counts.items():
            actual = int(conn.execute(f'SELECT COUNT(*) FROM "{tbl}";').fetchone()[0])
            if actual != exp:
                raise RuntimeError(f"SQLite row count mismatch in {tbl}: expected {exp}, got {actual}")
    except Exception:
        conn.close()
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise
    else:
        conn.close()

    # Same-filesystem atomic swap — preserves previous DB if anything failed above
    os.replace(tmp_path, db_path)


def run_pipeline(config: PipelineConfig) -> dict[str, Any]:
    """Execute the full end-to-end clinical data pipeline and return a JSON-serializable report."""
    t0 = time.perf_counter()
    input_dir = config.input_dir.resolve()
    output_dir = config.output_dir.resolve()
    output_dir.mkdir(parents=True, exist_ok=True)

    # Preflight: validate all 4 required files exist before doing any writes
    paths = {key: input_dir / fname for key, fname in REQUIRED_FILES.items()}
    missing = [str(p.name) for p in paths.values() if not p.exists()]
    if missing:
        raise FileNotFoundError(f"Missing required CSV files in {input_dir}: {', '.join(missing)}")

    # Read & validate all 4 CSVs (malformed lines quarantined; 0-byte / missing-header fail fast)
    raw_patients, raw_p_count, mal_p = _ingest_csv_safe(paths["patients"], "patients.csv")
    raw_cond, raw_c_count, mal_c = _ingest_csv_safe(paths["conditions"], "conditions.csv")
    raw_med, raw_m_count, mal_m = _ingest_csv_safe(paths["medications"], "medications.csv")
    raw_obs, raw_o_count, mal_o = _ingest_csv_safe(paths["observations"], "observations.csv")

    raw_row_counts = {
        "patients.csv": raw_p_count,
        "conditions.csv": raw_c_count,
        "medications.csv": raw_m_count,
        "observations.csv": raw_o_count,
    }

    salt, salt_source = config.get_salt()
    rule_counts: dict[str, dict[str, int]] = {
        "patients.csv": {},
        "conditions.csv": {},
        "medications.csv": {},
        "observations.csv": {},
    }

    def _bump(file_name: str, rule: str, n: int = 1) -> None:
        if n <= 0:
            return
        rule_counts[file_name][rule] = rule_counts[file_name].get(rule, 0) + n

    for fname, mal_list in (
        ("patients.csv", mal_p),
        ("conditions.csv", mal_c),
        ("medications.csv", mal_m),
        ("observations.csv", mal_o),
    ):
        for _, _, _, reason, _ in mal_list:
            _bump(fname, reason)

    # ------------------------------------------------------------------
    # 1. PATIENTS
    # ------------------------------------------------------------------
    q_patients: list[tuple[int, str, str, str, str]] = list(mal_p)
    valid_patient_rows: list[dict[str, Any]] = []
    id_map: dict[str, str] = {}
    shift_map: dict[str, int] = {}
    birth_date_map: dict[str, str] = {}
    seen_patient_lines: set[tuple[str, ...]] = set()
    seen_patient_ids: set[str] = set()

    cols_p = [c for c in raw_patients.columns if c != "_source_row"]
    for row in raw_patients.iter_rows(named=True):
        row_idx = int(row["_source_row"])
        sig = tuple(row.get(c, "") or "" for c in cols_p)
        raw_id = (row.get("Id") or "").strip()
        pseudo_id = make_pseudo_id(raw_id, salt) if raw_id else "UNKNOWN"

        if sig in seen_patient_lines:
            q_patients.append((row_idx, pseudo_id, "EXACT_DUPLICATE", "exact_duplicate_row", "duplicate_patient_row"))
            _bump("patients.csv", "exact_duplicate_row")
            continue
        seen_patient_lines.add(sig)

        if not raw_id:
            q_patients.append((row_idx, "UNKNOWN", "MISSING_ID", "missing_patient_id", "blank_Id"))
            _bump("patients.csv", "missing_patient_id")
            continue

        if raw_id in seen_patient_ids:
            q_patients.append((row_idx, pseudo_id, "DUPLICATE_ID", "duplicate_patient_id", "duplicate_Id_key"))
            _bump("patients.csv", "duplicate_patient_id")
            continue

        birth_d, birth_err = _validate_iso_date(row.get("BIRTHDATE"), config.min_valid_year, config.max_valid_year)
        if birth_d is None:
            q_patients.append(
                (row_idx, pseudo_id, "INVALID_BIRTHDATE", birth_err or "missing_birthdate", "invalid_BIRTHDATE")
            )
            _bump("patients.csv", birth_err or "missing_birthdate")
            continue

        death_raw = (row.get("DEATHDATE") or "").strip()
        death_d, death_err = _validate_iso_date(death_raw, config.min_valid_year, config.max_valid_year)
        if death_raw and death_d is None:
            q_patients.append(
                (row_idx, pseudo_id, "INVALID_DEATHDATE", death_err or "invalid_deathdate", "invalid_DEATHDATE")
            )
            _bump("patients.csv", death_err or "invalid_deathdate")
            continue
        if death_d is not None and death_d < birth_d:
            q_patients.append(
                (row_idx, pseudo_id, "IMPOSSIBLE_DATE_ORDER", "death_before_birth", "DEATHDATE<BIRTHDATE")
            )
            _bump("patients.csv", "death_before_birth")
            continue

        seen_patient_ids.add(raw_id)
        id_map[raw_id] = pseudo_id
        shift_days = (
            compute_date_shift_days(raw_id, salt, config.date_shift_min_days, config.date_shift_max_days)
            if config.enable_date_shift
            else 0
        )
        shift_map[pseudo_id] = shift_days
        b_iso = birth_d.isoformat()
        birth_date_map[pseudo_id] = b_iso

        valid_patient_rows.append(
            {
                "patient_id": pseudo_id,
                "birth_date": b_iso,
                "death_date": death_d.isoformat() if death_d else None,
                "gender": (row.get("GENDER") or "").strip() or None,
                "race": (row.get("RACE") or "").strip() or None,
                "ethnicity": (row.get("ETHNICITY") or "").strip() or None,
                "source_row": row_idx,
            }
        )

    patients_df = pl.DataFrame(
        valid_patient_rows,
        schema={
            "patient_id": pl.String,
            "birth_date": pl.String,
            "death_date": pl.String,
            "gender": pl.String,
            "race": pl.String,
            "ethnicity": pl.String,
            "source_row": pl.Int64,
        },
    )

    id_lookup_df = pl.DataFrame(
        {"PATIENT": list(id_map.keys()), "patient_id": list(id_map.values())},
        schema={"PATIENT": pl.String, "patient_id": pl.String},
    )
    birth_shift_df = pl.DataFrame(
        {
            "patient_id": list(birth_date_map.keys()),
            "_birth_date_ref": list(birth_date_map.values()),
            "_shift_days": [shift_map[pid] for pid in birth_date_map.keys()],
        },
        schema={"patient_id": pl.String, "_birth_date_ref": pl.String, "_shift_days": pl.Int32},
    )

    def _strict_date_cols(col_name: str, alias_prefix: str, alias_dt: str, alias_fmt_ok: str) -> list[pl.Expr]:
        fmt_ok = pl.col(col_name).str.contains(STRICT_DATE_OR_TS_PATTERN)
        prefix = pl.when(fmt_ok).then(pl.col(col_name).str.slice(0, 10)).otherwise(None)
        parsed = prefix.str.to_date("%Y-%m-%d", strict=False)
        return [
            fmt_ok.alias(alias_fmt_ok),
            prefix.alias(alias_prefix),
            parsed.alias(alias_dt),
        ]

    # ------------------------------------------------------------------
    # 2. CONDITIONS
    # ------------------------------------------------------------------
    cond_data_cols = [c for c in raw_cond.columns if c != "_source_row"]
    cond_dedup_key = raw_cond.with_columns(
        pl.col("_source_row").rank("ordinal").over(cond_data_cols).alias("_dup_rank")
    )
    cond_dups = cond_dedup_key.filter(pl.col("_dup_rank") > 1)
    cond_unique = cond_dedup_key.filter(pl.col("_dup_rank") == 1).drop("_dup_rank")
    _bump("conditions.csv", "exact_duplicate_row", cond_dups.height)

    q_cond_frames: list[pl.DataFrame] = [_make_quarantine_df("conditions.csv", mal_c)]
    if cond_dups.height > 0:
        cond_dups_mapped = cond_dups.join(id_lookup_df, on="PATIENT", how="left")
        q_cond_frames.append(
            cond_dups_mapped.select(
                [
                    pl.lit("conditions.csv").alias("source_file"),
                    pl.col("_source_row").cast(pl.Int64).alias("source_row"),
                    pl.col("patient_id").fill_null("UNKNOWN").alias("pseudo_patient_id"),
                    pl.lit("EXACT_DUPLICATE").alias("rule_code"),
                    pl.lit("exact_duplicate_row").alias("reason"),
                    pl.lit("duplicate_condition_row").alias("detail"),
                ]
            )
        )

    cond_joined = cond_unique.join(id_lookup_df, on="PATIENT", how="left").join(
        birth_shift_df, on="patient_id", how="left"
    )
    cond_joined = cond_joined.with_columns(
        _strict_date_cols("START", "_start_prefix", "_start_dt", "_start_fmt_ok")
        + _strict_date_cols("STOP", "_stop_prefix", "_stop_dt", "_stop_fmt_ok")
    )
    has_cond_stop = pl.col("STOP") != "" if "STOP" in cond_joined.columns else pl.lit(False)
    stop_invalid = (
        has_cond_stop & (~pl.col("_stop_fmt_ok"))
        if "STOP" in cond_joined.columns
        else pl.lit(False)
    )
    stop_impossible = (
        has_cond_stop & pl.col("_stop_fmt_ok") & pl.col("_stop_dt").is_null()
        if "STOP" in cond_joined.columns
        else pl.lit(False)
    )
    stop_before = (
        has_cond_stop & pl.col("_stop_dt").is_not_null() & (pl.col("_stop_prefix") < pl.col("_start_prefix"))
        if "STOP" in cond_joined.columns
        else pl.lit(False)
    )

    cond_reason = (
        pl.when(pl.col("patient_id").is_null())
        .then(pl.lit("unknown_patient"))
        .when(pl.col("CODE") == "")
        .then(pl.lit("missing_code"))
        .when(pl.col("START") == "")
        .then(pl.lit("missing_start_date"))
        .when(~pl.col("_start_fmt_ok"))
        .then(pl.lit("invalid_date_format"))
        .when(pl.col("_start_dt").is_null())
        .then(pl.lit("impossible_start_date"))
        .when(
            (pl.col("_start_dt").dt.year() < config.min_valid_year)
            | (pl.col("_start_dt").dt.year() > config.max_valid_year)
        )
        .then(pl.lit("out_of_range_start_year"))
        .when(pl.col("_start_prefix") < pl.col("_birth_date_ref"))
        .then(pl.lit("event_before_birth"))
        .when(stop_invalid)
        .then(pl.lit("invalid_stop_date_format"))
        .when(stop_impossible)
        .then(pl.lit("impossible_stop_date"))
        .when(stop_before)
        .then(pl.lit("stop_before_start"))
        .otherwise(None)
    )
    cond_checked = cond_joined.with_columns(cond_reason.alias("_reject_reason"))
    cond_rejected = cond_checked.filter(pl.col("_reject_reason").is_not_null())
    if cond_rejected.height > 0:
        for reason_val, cnt in cond_rejected.group_by("_reject_reason").len().iter_rows():
            _bump("conditions.csv", str(reason_val), int(cnt))
        q_cond_frames.append(
            cond_rejected.select(
                [
                    pl.lit("conditions.csv").alias("source_file"),
                    pl.col("_source_row").cast(pl.Int64).alias("source_row"),
                    pl.col("patient_id").fill_null("UNKNOWN").alias("pseudo_patient_id"),
                    pl.col("_reject_reason").str.to_uppercase().alias("rule_code"),
                    pl.col("_reject_reason").alias("reason"),
                    (pl.lit("code=") + pl.col("CODE").fill_null("")).alias("detail"),
                ]
            )
        )

    cond_clean_raw = cond_checked.filter(pl.col("_reject_reason").is_null())
    if "STOP" in cond_clean_raw.columns:
        _bump("conditions.csv", "kept_blank_stop_as_active", cond_clean_raw.filter(pl.col("STOP") == "").height)

    conditions_df = cond_clean_raw.select(
        [
            pl.col("patient_id"),
            pl.col("CODE").alias("code"),
            pl.col("DESCRIPTION").alias("description") if "DESCRIPTION" in cond_clean_raw.columns else pl.lit(None, dtype=pl.String).alias("description"),
            pl.col("_start_prefix").alias("start_date"),
            (
                pl.when(pl.col("STOP") == "").then(None).otherwise(pl.col("_stop_prefix")).alias("stop_date")
                if "STOP" in cond_clean_raw.columns
                else pl.lit(None, dtype=pl.String).alias("stop_date")
            ),
            pl.col("_source_row").cast(pl.Int64).alias("source_row"),
        ]
    )

    # ------------------------------------------------------------------
    # 3. MEDICATIONS
    # ------------------------------------------------------------------
    med_data_cols = [c for c in raw_med.columns if c != "_source_row"]
    med_dedup_key = raw_med.with_columns(
        pl.col("_source_row").rank("ordinal").over(med_data_cols).alias("_dup_rank")
    )
    med_dups = med_dedup_key.filter(pl.col("_dup_rank") > 1)
    med_unique = med_dedup_key.filter(pl.col("_dup_rank") == 1).drop("_dup_rank")
    _bump("medications.csv", "exact_duplicate_row", med_dups.height)

    q_med_frames: list[pl.DataFrame] = [_make_quarantine_df("medications.csv", mal_m)]
    if med_dups.height > 0:
        med_dups_mapped = med_dups.join(id_lookup_df, on="PATIENT", how="left")
        q_med_frames.append(
            med_dups_mapped.select(
                [
                    pl.lit("medications.csv").alias("source_file"),
                    pl.col("_source_row").cast(pl.Int64).alias("source_row"),
                    pl.col("patient_id").fill_null("UNKNOWN").alias("pseudo_patient_id"),
                    pl.lit("EXACT_DUPLICATE").alias("rule_code"),
                    pl.lit("exact_duplicate_row").alias("reason"),
                    pl.lit("duplicate_medication_row").alias("detail"),
                ]
            )
        )

    unique_drugs = med_unique.select(["CODE", "DESCRIPTION"]).unique()
    norm_rows = []
    for code_val, desc_val in unique_drugs.iter_rows():
        gen, method = normalize_generic_drug(desc_val, code_val)
        norm_rows.append((code_val, desc_val, gen, method))
    drug_map_df = pl.DataFrame(
        {
            "CODE": [r[0] for r in norm_rows],
            "DESCRIPTION": [r[1] for r in norm_rows],
            "_generic_name": [r[2] for r in norm_rows],
            "_norm_method": [r[3] for r in norm_rows],
        },
        schema={
            "CODE": pl.String,
            "DESCRIPTION": pl.String,
            "_generic_name": pl.String,
            "_norm_method": pl.String,
        },
    )

    med_joined = (
        med_unique.join(id_lookup_df, on="PATIENT", how="left")
        .join(birth_shift_df, on="patient_id", how="left")
        .join(drug_map_df, on=["CODE", "DESCRIPTION"], how="left")
    )
    med_joined = med_joined.with_columns(
        _strict_date_cols("START", "_start_prefix", "_start_dt", "_start_fmt_ok")
        + _strict_date_cols("STOP", "_stop_prefix", "_stop_dt", "_stop_fmt_ok")
    )
    has_med_stop = pl.col("STOP") != "" if "STOP" in med_joined.columns else pl.lit(False)
    med_stop_invalid = has_med_stop & (~pl.col("_stop_fmt_ok")) if "STOP" in med_joined.columns else pl.lit(False)
    med_stop_impossible = (
        has_med_stop & pl.col("_stop_fmt_ok") & pl.col("_stop_dt").is_null()
        if "STOP" in med_joined.columns
        else pl.lit(False)
    )
    med_stop_before = (
        has_med_stop & pl.col("_stop_dt").is_not_null() & (pl.col("_stop_prefix") < pl.col("_start_prefix"))
        if "STOP" in med_joined.columns
        else pl.lit(False)
    )

    med_reason = (
        pl.when(pl.col("patient_id").is_null())
        .then(pl.lit("unknown_patient"))
        .when(pl.col("CODE") == "")
        .then(pl.lit("missing_code"))
        .when(pl.col("_generic_name").is_null() | (pl.col("_generic_name") == ""))
        .then(pl.lit("missing_drug_name"))
        .when(pl.col("START") == "")
        .then(pl.lit("missing_start_date"))
        .when(~pl.col("_start_fmt_ok"))
        .then(pl.lit("invalid_date_format"))
        .when(pl.col("_start_dt").is_null())
        .then(pl.lit("impossible_start_date"))
        .when(
            (pl.col("_start_dt").dt.year() < config.min_valid_year)
            | (pl.col("_start_dt").dt.year() > config.max_valid_year)
        )
        .then(pl.lit("out_of_range_start_year"))
        .when(pl.col("_start_prefix") < pl.col("_birth_date_ref"))
        .then(pl.lit("event_before_birth"))
        .when(med_stop_invalid)
        .then(pl.lit("invalid_stop_date_format"))
        .when(med_stop_impossible)
        .then(pl.lit("impossible_stop_date"))
        .when(med_stop_before)
        .then(pl.lit("stop_before_start"))
        .otherwise(None)
    )
    med_checked = med_joined.with_columns(med_reason.alias("_reject_reason"))
    med_rejected = med_checked.filter(pl.col("_reject_reason").is_not_null())
    if med_rejected.height > 0:
        for reason_val, cnt in med_rejected.group_by("_reject_reason").len().iter_rows():
            _bump("medications.csv", str(reason_val), int(cnt))
        q_med_frames.append(
            med_rejected.select(
                [
                    pl.lit("medications.csv").alias("source_file"),
                    pl.col("_source_row").cast(pl.Int64).alias("source_row"),
                    pl.col("patient_id").fill_null("UNKNOWN").alias("pseudo_patient_id"),
                    pl.col("_reject_reason").str.to_uppercase().alias("rule_code"),
                    pl.col("_reject_reason").alias("reason"),
                    (pl.lit("code=") + pl.col("CODE").fill_null("")).alias("detail"),
                ]
            )
        )

    med_clean_raw = med_checked.filter(pl.col("_reject_reason").is_null())
    if "STOP" in med_clean_raw.columns:
        _bump("medications.csv", "kept_blank_stop_as_active", med_clean_raw.filter(pl.col("STOP") == "").height)
    _bump("medications.csv", "normalized_generic_drug", med_clean_raw.height)
    _bump(
        "medications.csv",
        "timestamp_to_calendar_date",
        med_clean_raw.filter(pl.col("START").str.len_chars() > 10).height,
    )

    medications_df = med_clean_raw.select(
        [
            pl.col("patient_id"),
            pl.col("CODE").alias("code"),
            pl.col("_generic_name").alias("generic_name"),
            pl.col("DESCRIPTION").alias("description_raw"),
            pl.col("_start_prefix").alias("start_date"),
            (
                pl.when(pl.col("STOP") == "").then(None).otherwise(pl.col("_stop_prefix")).alias("stop_date")
                if "STOP" in med_clean_raw.columns
                else pl.lit(None, dtype=pl.String).alias("stop_date")
            ),
            (
                pl.when(pl.col("REASONCODE") == "").then(None).otherwise(pl.col("REASONCODE")).alias("reason_code")
                if "REASONCODE" in med_clean_raw.columns
                else pl.lit(None, dtype=pl.String).alias("reason_code")
            ),
            pl.col("_norm_method").alias("norm_method"),
            pl.col("_source_row").cast(pl.Int64).alias("source_row"),
        ]
    )

    # ------------------------------------------------------------------
    # 4. OBSERVATIONS
    # ------------------------------------------------------------------
    obs_data_cols = [c for c in raw_obs.columns if c != "_source_row"]
    obs_dedup_key = raw_obs.with_columns(
        pl.col("_source_row").rank("ordinal").over(obs_data_cols).alias("_dup_rank")
    )
    obs_dups = obs_dedup_key.filter(pl.col("_dup_rank") > 1)
    obs_unique = obs_dedup_key.filter(pl.col("_dup_rank") == 1).drop("_dup_rank")
    _bump("observations.csv", "exact_duplicate_row", obs_dups.height)

    q_obs_frames: list[pl.DataFrame] = [_make_quarantine_df("observations.csv", mal_o)]
    if obs_dups.height > 0:
        obs_dups_mapped = obs_dups.join(id_lookup_df, on="PATIENT", how="left")
        q_obs_frames.append(
            obs_dups_mapped.select(
                [
                    pl.lit("observations.csv").alias("source_file"),
                    pl.col("_source_row").cast(pl.Int64).alias("source_row"),
                    pl.col("patient_id").fill_null("UNKNOWN").alias("pseudo_patient_id"),
                    pl.lit("EXACT_DUPLICATE").alias("rule_code"),
                    pl.lit("exact_duplicate_row").alias("reason"),
                    pl.lit("duplicate_observation_row").alias("detail"),
                ]
            )
        )

    unique_obs_vals = obs_unique.select(["CODE", "VALUE", "UNITS"]).unique()
    norm_obs_rows: list[tuple[str, str, str, float | None, str | None, bool, str, str | None]] = []
    for c_val, v_val, u_val in unique_obs_vals.iter_rows():
        res = normalize_lab_observation(c_val, v_val, u_val)
        norm_obs_rows.append(
            (c_val, v_val, u_val, res.value, res.unit, res.converted, res.status, res.reason)
        )
    obs_map_df = pl.DataFrame(
        {
            "CODE": [r[0] for r in norm_obs_rows],
            "VALUE": [r[1] for r in norm_obs_rows],
            "UNITS": [r[2] for r in norm_obs_rows],
            "_val_num": [r[3] for r in norm_obs_rows],
            "_unit_norm": [r[4] for r in norm_obs_rows],
            "_unit_converted": [r[5] for r in norm_obs_rows],
            "_unit_status": [r[6] for r in norm_obs_rows],
            "_unit_reason": [r[7] for r in norm_obs_rows],
        },
        schema={
            "CODE": pl.String,
            "VALUE": pl.String,
            "UNITS": pl.String,
            "_val_num": pl.Float64,
            "_unit_norm": pl.String,
            "_unit_converted": pl.Boolean,
            "_unit_status": pl.String,
            "_unit_reason": pl.String,
        },
    )

    obs_joined = (
        obs_unique.join(id_lookup_df, on="PATIENT", how="left")
        .join(birth_shift_df, on="patient_id", how="left")
        .join(obs_map_df, on=["CODE", "VALUE", "UNITS"], how="left")
    )
    obs_joined = obs_joined.with_columns(
        _strict_date_cols("DATE", "_obs_prefix", "_obs_dt", "_obs_fmt_ok")
    )

    obs_reason = (
        pl.when(pl.col("patient_id").is_null())
        .then(pl.lit("unknown_patient"))
        .when(pl.col("CODE") == "")
        .then(pl.lit("missing_code"))
        .when(pl.col("DATE") == "")
        .then(pl.lit("missing_date"))
        .when(~pl.col("_obs_fmt_ok"))
        .then(pl.lit("invalid_date_format"))
        .when(pl.col("_obs_dt").is_null())
        .then(pl.lit("impossible_date"))
        .when(
            (pl.col("_obs_dt").dt.year() < config.min_valid_year)
            | (pl.col("_obs_dt").dt.year() > config.max_valid_year)
        )
        .then(pl.lit("out_of_range_year"))
        .when(pl.col("_obs_prefix") < pl.col("_birth_date_ref"))
        .then(pl.lit("event_before_birth"))
        .when(pl.col("_unit_status").is_in(["incompatible_unit", "implausible_value"]))
        .then(pl.col("_unit_status"))
        .when((pl.col("CODE") == HBA1C_LOINC_CODE) & (pl.col("_unit_status") == "non_numeric"))
        .then(pl.lit("non_numeric_hba1c_value"))
        .when(
            pl.col("CODE").is_in(list(CONTROLLED_NUMERIC_LOINCS))
            & (pl.col("_unit_status") == "non_numeric")
        )
        .then(pl.lit("non_numeric_controlled_lab"))
        .otherwise(None)
    )
    obs_checked = obs_joined.with_columns(obs_reason.alias("_reject_reason"))
    obs_rejected = obs_checked.filter(pl.col("_reject_reason").is_not_null())
    if obs_rejected.height > 0:
        for reason_val, cnt in obs_rejected.group_by("_reject_reason").len().iter_rows():
            _bump("observations.csv", str(reason_val), int(cnt))
        q_obs_frames.append(
            obs_rejected.select(
                [
                    pl.lit("observations.csv").alias("source_file"),
                    pl.col("_source_row").cast(pl.Int64).alias("source_row"),
                    pl.col("patient_id").fill_null("UNKNOWN").alias("pseudo_patient_id"),
                    pl.col("_reject_reason").str.to_uppercase().alias("rule_code"),
                    pl.col("_reject_reason").alias("reason"),
                    (
                        pl.lit("code=")
                        + pl.col("CODE").fill_null("")
                        + pl.lit(";")
                        + pl.col("_unit_reason").fill_null("")
                    ).alias("detail"),
                ]
            )
        )

    obs_clean_raw = obs_checked.filter(pl.col("_reject_reason").is_null())
    _bump("observations.csv", "unit_converted", obs_clean_raw.filter(pl.col("_unit_converted")).height)
    _bump(
        "observations.csv",
        "timestamp_to_calendar_date",
        obs_clean_raw.filter(pl.col("DATE").str.len_chars() > 10).height,
    )
    _bump("observations.csv", "kept_blank_units", obs_clean_raw.filter(pl.col("UNITS") == "").height)
    _bump("observations.csv", "kept_text_values", obs_clean_raw.filter(pl.col("_val_num").is_null()).height)
    if "ENCOUNTER" in obs_clean_raw.columns:
        _bump(
            "observations.csv",
            "kept_blank_encounter_qol_row",
            obs_clean_raw.filter(pl.col("ENCOUNTER") == "").height,
        )

    observations_df = obs_clean_raw.select(
        [
            pl.col("patient_id"),
            pl.col("CODE").alias("code"),
            pl.col("DESCRIPTION").alias("description") if "DESCRIPTION" in obs_clean_raw.columns else pl.lit(None, dtype=pl.String).alias("description"),
            pl.col("_obs_prefix").alias("obs_date"),
            pl.col("_val_num").alias("value_numeric"),
            pl.when(pl.col("_val_num").is_null())
            .then(pl.when(pl.col("VALUE") == "").then(None).otherwise(pl.col("VALUE")))
            .otherwise(None)
            .alias("value_text"),
            pl.when(pl.col("_unit_norm") == "").then(None).otherwise(pl.col("_unit_norm")).alias("unit"),
            pl.col("_unit_converted").alias("unit_converted"),
            pl.col("_source_row").cast(pl.Int64).alias("source_row"),
        ]
    )

    # ------------------------------------------------------------------
    # 5. LEAP-YEAR-SAFE DATE SHIFTING & MANDATORY INVARIANCE PROOF
    # ------------------------------------------------------------------
    unshifted_funnel = _compute_research_answer_from_dfs(
        patients_df, conditions_df, medications_df, observations_df
    )
    adjusted_shift_count = 0

    if config.enable_date_shift and patients_df.height > 0:
        met_first_check = (
            medications_df.filter(
                (pl.col("generic_name") == METFORMIN_GENERIC_NAME)
                & pl.col("start_date").is_not_null()
            )
            .group_by("patient_id")
            .agg(pl.col("start_date").min().alias("_first_met"))
        )
        check_rows = (
            patients_df.select(["patient_id", "birth_date"])
            .join(met_first_check, on="patient_id", how="inner")
            .join(birth_shift_df.select(["patient_id", "_shift_days"]), on="patient_id", how="inner")
        )
        adjusted_shifts: dict[str, int] = {}
        for pid, b_str, m_str, s_days in check_rows.iter_rows():
            chosen = _choose_invariant_shift_days(
                birth_str=b_str,
                first_met_str=m_str,
                base_shift=int(s_days),
                min_days=config.date_shift_min_days,
                max_days=config.date_shift_max_days,
                min_valid_year=config.min_valid_year,
            )
            if chosen != int(s_days):
                adjusted_shifts[pid] = chosen

        adjusted_shift_count = len(adjusted_shifts)
        shift_tbl = birth_shift_df.select(["patient_id", "_shift_days"])
        if adjusted_shifts:
            adj_df = pl.DataFrame(
                {
                    "patient_id": list(adjusted_shifts.keys()),
                    "_adj_shift": list(adjusted_shifts.values()),
                },
                schema={"patient_id": pl.String, "_adj_shift": pl.Int32},
            )
            shift_tbl = (
                shift_tbl.join(adj_df, on="patient_id", how="left")
                .with_columns(pl.coalesce([pl.col("_adj_shift"), pl.col("_shift_days")]).alias("_shift_days"))
                .drop("_adj_shift")
            )

        def _apply_shift(df: pl.DataFrame, date_cols: list[str]) -> pl.DataFrame:
            out = df.join(shift_tbl, on="patient_id", how="left")
            exprs = [
                pl.when(pl.col(c).is_not_null())
                .then(
                    (
                        pl.col(c).str.to_date("%Y-%m-%d")
                        + pl.duration(days=pl.col("_shift_days"))
                    ).dt.strftime("%Y-%m-%d")
                )
                .otherwise(None)
                .alias(c)
                for c in date_cols
            ]
            return out.with_columns(exprs).drop("_shift_days")

        patients_df = _apply_shift(patients_df, ["birth_date", "death_date"])
        conditions_df = _apply_shift(conditions_df, ["start_date", "stop_date"])
        medications_df = _apply_shift(medications_df, ["start_date", "stop_date"])
        observations_df = _apply_shift(observations_df, ["obs_date"])

    shifted_funnel = _compute_research_answer_from_dfs(
        patients_df, conditions_df, medications_df, observations_df
    )
    invariance_verified = unshifted_funnel == shifted_funnel
    if not invariance_verified:
        raise DateShiftInvarianceError(
            f"Date-shift invariance FAILED: unshifted={unshifted_funnel}, shifted={shifted_funnel}"
        )

    # ------------------------------------------------------------------
    # 6. ASSEMBLE QUARANTINE LOG & RULE IMPACT SUMMARY
    # ------------------------------------------------------------------
    all_q_frames = [_make_quarantine_df("patients.csv", q_patients)]
    all_q_frames.extend(q_cond_frames)
    all_q_frames.extend(q_med_frames)
    all_q_frames.extend(q_obs_frames)
    quarantine_df = pl.concat(all_q_frames, how="vertical")

    summary_rows = [
        {"source_file": fname, "rule_name": rule_name, "rows_affected": int(cnt)}
        for fname, rules in rule_counts.items()
        for rule_name, cnt in sorted(rules.items())
    ]
    rule_summary_df = pl.DataFrame(
        summary_rows,
        schema={"source_file": pl.String, "rule_name": pl.String, "rows_affected": pl.Int64},
    ) if summary_rows else pl.DataFrame(
        schema={"source_file": pl.String, "rule_name": pl.String, "rows_affected": pl.Int64}
    )

    clean_row_counts = {
        "patients.csv": patients_df.height,
        "conditions.csv": conditions_df.height,
        "medications.csv": medications_df.height,
        "observations.csv": observations_df.height,
    }

    # ------------------------------------------------------------------
    # 7. ATOMIC WRITES (Parquet + verified SQLite swap + JSON report)
    # ------------------------------------------------------------------
    elapsed_sec = round(time.perf_counter() - t0, 2)
    report: dict[str, Any] = {
        "raw_row_counts": raw_row_counts,
        "clean_row_counts": clean_row_counts,
        "quarantined_row_count": quarantine_df.height,
        "salt_source": salt_source,
        "date_shift_enabled": config.enable_date_shift,
        "date_shift_range_days": [config.date_shift_min_days, config.date_shift_max_days],
        "date_shift_boundary_adjustments": adjusted_shift_count,
        "date_shift_invariance_verified": invariance_verified,
        "cohort_funnel_unshifted": unshifted_funnel,
        "cohort_funnel_final": shifted_funnel,
        "research_question_answer": shifted_funnel["hba1c_gt_5_7_after_first_met"],
        "rule_impact": rule_counts,
        "min_cell_size": config.min_cell_size,
        "elapsed_seconds": elapsed_sec,
    }

    _write_sqlite_store_atomic(
        db_path=output_dir / "clinical_clean.db",
        patients_df=patients_df,
        conditions_df=conditions_df,
        medications_df=medications_df,
        observations_df=observations_df,
        quarantine_df=quarantine_df,
        rule_summary_df=rule_summary_df,
        metadata=report,
    )

    _atomic_write_parquet(patients_df, output_dir / "patients.parquet")
    _atomic_write_parquet(conditions_df, output_dir / "conditions.parquet")
    _atomic_write_parquet(medications_df, output_dir / "medications.parquet")
    _atomic_write_parquet(observations_df, output_dir / "observations.parquet")
    _atomic_write_parquet(quarantine_df, output_dir / "quarantine_log.parquet")

    tmp_csv = output_dir / f".rule_impact_summary.csv.{os.getpid()}.tmp"
    rule_summary_df.write_csv(tmp_csv)
    os.replace(tmp_csv, output_dir / "rule_impact_summary.csv")

    report_path = output_dir / "pipeline_report.json"
    tmp_rep = output_dir / f".pipeline_report.json.{os.getpid()}.tmp"
    tmp_rep.write_text(json.dumps(report, indent=2), encoding="utf-8")
    os.replace(tmp_rep, report_path)

    # ------------------------------------------------------------------
    # 8. AUTOMATED PHI LEAK SCANNER (excluding hidden .clinical_salt)
    # ------------------------------------------------------------------
    leaks = scan_for_phi_leaks(raw_patients, output_dir, exclude_files=(".clinical_salt",))
    report["phi_leak_scan"] = {
        "passed": len(leaks) == 0,
        "total_findings": len(leaks),
        "findings": [
            {
                "artifact": f.artifact,
                "category": f.category,
                "count": f.count,
                "sample": f.sample_redacted,
            }
            for f in leaks
        ],
    }
    tmp_rep.write_text(json.dumps(report, indent=2), encoding="utf-8")
    os.replace(tmp_rep, report_path)
    return report
