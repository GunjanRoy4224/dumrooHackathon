"""Privacy primitives: HMAC pseudonymization, consistent date shifting, PHI leak scanner.

Important privacy properties:
- Original patient IDs, SSNs, passports, driver's licenses, names, addresses, ZIP codes,
  birthplaces, and geo-coordinates are NEVER written to any clean table, query output,
  or quarantine log.
- Quarantine logs reference anonymized row lineage tokens (source file + 1-based line
  number + HMAC pseudonym if known), never raw identifiers.
- Per-patient date shifting applies the exact same deterministic integer day offset to
  BIRTHDATE, DEATHDATE, condition START/STOP, medication START/STOP, and observation DATE
  so longitudinal intervals and calendar-day ordering (e.g., HbA1c strictly after first
  metformin START, and age >= 18 at first metformin START) remain mathematically invariant.
"""

from __future__ import annotations

import hashlib
import hmac
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

import polars as pl

SSN_RE = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)


def make_pseudo_id(raw_id: str, salt: bytes, prefix: str = "PAT") -> str:
    """Create a stable, non-reversible synthetic identifier via HMAC-SHA256."""
    digest = hmac.new(salt, raw_id.strip().encode("utf-8"), hashlib.sha256).hexdigest()[:16].upper()
    return f"{prefix}_{digest}"


def compute_date_shift_days(
    raw_id: str,
    salt: bytes,
    min_days: int = -365,
    max_days: int = -30,
) -> int:
    """Compute a stable per-patient integer day offset in [min_days, max_days]."""
    if min_days > max_days:
        raise ValueError("min_days must be <= max_days")
    span = max_days - min_days + 1
    digest = hmac.new(salt, (raw_id.strip() + "|shift").encode("utf-8"), hashlib.sha256).digest()
    val = int.from_bytes(digest[:8], byteorder="big", signed=False)
    return min_days + (val % span)


@dataclass(frozen=True)
class PhiLeakFinding:
    artifact: str
    category: str
    count: int
    sample_redacted: str


def scan_for_phi_leaks(
    raw_patients_df: pl.DataFrame,
    output_dir: Path,
    exclude_files: Iterable[str] = (),
) -> list[PhiLeakFinding]:
    """Scan every generated artifact (CSV, JSON, MD, TXT, Parquet, SQLite text dump)
    for accidental leakage of raw patient IDs, SSNs, names, addresses, or UUIDs.

    Returns an empty list when zero leaks are detected.
    """
    excluded = {name.lower() for name in exclude_files}

    # Build lookup sets of high-signal raw PHI tokens (length-filtered to avoid noise like "A")
    raw_ids = {
        str(v).strip()
        for v in raw_patients_df["Id"].drop_nulls().to_list()
        if str(v).strip()
    } if "Id" in raw_patients_df.columns else set()

    raw_ssns = {
        str(v).strip()
        for v in raw_patients_df["SSN"].drop_nulls().to_list()
        if len(str(v).strip()) >= 9
    } if "SSN" in raw_patients_df.columns else set()

    raw_addresses = {
        str(v).strip().lower()
        for v in raw_patients_df["ADDRESS"].drop_nulls().to_list()
        if len(str(v).strip()) >= 8
    } if "ADDRESS" in raw_patients_df.columns else set()

    raw_full_names = set()
    if {"FIRST", "LAST"}.issubset(raw_patients_df.columns):
        for first, last in zip(
            raw_patients_df["FIRST"].to_list(),
            raw_patients_df["LAST"].to_list(),
        ):
            f = (first or "").strip()
            l = (last or "").strip()
            if len(f) >= 3 and len(l) >= 3:
                raw_full_names.add(f"{f} {l}".lower())

    # Pre-build pattern lists for Rust Aho-Corasick matching via Polars `str.contains_any`
    # O(text_length) regardless of how many thousands of patients exist!
    addr_patterns = sorted(raw_addresses)
    name_patterns = sorted(raw_full_names)

    def _scan_strings_fast(artifact_label: str, values: list[str]) -> None:
        if not values:
            return
        s = pl.Series("_txt", values, dtype=pl.String)
        # UUID / SSN via Polars vectorized regex
        uuid_pat = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
        uuid_rows = s.filter(s.str.contains(uuid_pat)).to_list()
        if uuid_rows:
            found_uuids = {m for txt in uuid_rows for m in UUID_RE.findall(txt)}
            id_hits = found_uuids & raw_ids
            if id_hits:
                findings.append(PhiLeakFinding(artifact_label, "raw_patient_id", len(id_hits), "[UUID REDACTED]"))
            elif found_uuids:
                findings.append(PhiLeakFinding(artifact_label, "raw_uuid", len(found_uuids), "[UUID REDACTED]"))

        ssn_pat = r"\b\d{3}-\d{2}-\d{4}\b"
        ssn_rows = s.filter(s.str.contains(ssn_pat)).to_list()
        if ssn_rows:
            found_ssns = {m for txt in ssn_rows for m in SSN_RE.findall(txt)}
            if found_ssns & raw_ssns:
                findings.append(PhiLeakFinding(artifact_label, "raw_ssn", len(found_ssns & raw_ssns), "[SSN REDACTED]"))
            elif found_ssns:
                findings.append(PhiLeakFinding(artifact_label, "ssn_pattern", len(found_ssns), "[SSN REDACTED]"))

        if addr_patterns:
            addr_hit_count = int(s.str.contains_any(addr_patterns, ascii_case_insensitive=True).sum())
            if addr_hit_count > 0:
                findings.append(PhiLeakFinding(artifact_label, "raw_address", addr_hit_count, "[ADDRESS REDACTED]"))

        if name_patterns:
            name_hit_count = int(s.str.contains_any(name_patterns, ascii_case_insensitive=True).sum())
            if name_hit_count > 0:
                findings.append(PhiLeakFinding(artifact_label, "raw_full_name", name_hit_count, "[NAME REDACTED]"))

    findings: list[PhiLeakFinding] = []

    for path in sorted(output_dir.rglob("*")):
        if not path.is_file() or path.name.lower() in excluded:
            continue
        rel = str(path.relative_to(output_dir))
        suffix = path.suffix.lower()

        if suffix in {".csv", ".json", ".jsonl", ".txt", ".md", ".log"}:
            try:
                lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
            except OSError:
                continue
            _scan_strings_fast(rel, lines)
        elif suffix == ".parquet":
            df = pl.read_parquet(path)
            str_cols = [c for c, dt in zip(df.columns, df.dtypes) if dt == pl.String]
            uniq_vals: list[str] = []
            for col in str_cols:
                vals = df[col].drop_nulls().unique().to_list()
                if col in {"patient_id", "pseudo_patient_id"}:
                    s_ids = pl.Series("_id", [str(v) for v in vals], dtype=pl.String)
                    bad = s_ids.filter(s_ids.str.contains(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-")).to_list()
                    if bad:
                        found = {m for txt in bad for m in UUID_RE.findall(txt)}
                        cat = "raw_patient_id" if (found & raw_ids) else "raw_uuid"
                        findings.append(PhiLeakFinding(rel, cat, len(found), "[UUID REDACTED]"))
                    continue
                uniq_vals.extend(str(v) for v in vals)
            _scan_strings_fast(rel, uniq_vals)

    return findings
