"""Deep profiling script for the real Coherent 4-CSV dataset.

Inspects every real-world quirk before finalizing normalization rules.
Prints aggregate statistics only (NO raw patient names, SSNs, addresses, or IDs).
"""

from __future__ import annotations

from pathlib import Path
import polars as pl

DATA_DIR = Path(r"D:\clinical-data-platform\data")


def load(name: str) -> pl.DataFrame:
    return pl.read_csv(DATA_DIR / name, infer_schema=False, null_values=[])


def is_blank_expr(col: str) -> pl.Expr:
    return pl.col(col).is_null() | (pl.col(col).str.strip_chars() == "")


def is_blank_series(df: pl.DataFrame, col: str) -> int:
    return df.filter(is_blank_expr(col)).height


def main() -> None:
    patients = load("patients.csv")
    conditions = load("conditions.csv")
    meds = load("medications.csv")
    obs = load("observations.csv")

    print("=== ROW COUNTS & COLUMNS ===")
    for name, df in [("patients", patients), ("conditions", conditions), ("medications", meds), ("observations", obs)]:
        exact_dups = df.is_duplicated().sum()
        rows_removed = df.height - df.n_unique()
        print(f"{name}.csv: rows={df.height:,}, cols={len(df.columns)}, dup_involved={exact_dups:,}, exact_dup_extra_rows={rows_removed:,}")
        print(f"  columns: {df.columns}")

    print("\n=== PATIENTS ===")
    p_ids = set(patients["Id"].drop_nulls().to_list())
    print(f"Unique Id: {len(p_ids):,}, blank Id: {is_blank_series(patients, 'Id')}")
    print(f"BIRTHDATE lengths: {patients['BIRTHDATE'].str.len_chars().value_counts().to_dicts()}")
    print(f"BIRTHDATE min/max: {patients['BIRTHDATE'].min()} .. {patients['BIRTHDATE'].max()}")
    print(f"BIRTHDATE blank: {is_blank_series(patients, 'BIRTHDATE')}")
    d_blank = is_blank_series(patients, "DEATHDATE")
    dead = patients.filter(~is_blank_expr("DEATHDATE"))
    print(f"DEATHDATE blank: {d_blank:,}, nonblank: {dead.height:,} (nulls={patients['DEATHDATE'].is_null().sum():,})")
    if dead.height > 0:
        print(f"DEATHDATE min/max: {dead['DEATHDATE'].min()} .. {dead['DEATHDATE'].max()}")
        print(f"DEATHDATE < BIRTHDATE: {dead.filter(pl.col('DEATHDATE').str.slice(0,10) < pl.col('BIRTHDATE').str.slice(0,10)).height}")
    for col in ("GENDER", "RACE", "ETHNICITY"):
        print(f"  {col}: {patients[col].value_counts().to_dicts()}")

    print("\n=== ORPHAN PATIENT CHECK ===")
    for name, df in [("conditions", conditions), ("medications", meds), ("observations", obs)]:
        blank_p = is_blank_series(df, "PATIENT")
        orph = df.filter(pl.col("PATIENT").is_null() | ~pl.col("PATIENT").is_in(list(p_ids))).height
        print(f"  {name}.csv: blank_PATIENT={blank_p:,}, orphan_PATIENT={orph:,}")

    print("\n=== DATE/TIMESTAMP FORMATS & BLANKS ===")
    for name, df, dcols in [
        ("conditions", conditions, ["START", "STOP"]),
        ("medications", meds, ["START", "STOP"]),
        ("observations", obs, ["DATE"]),
    ]:
        for c in dcols:
            nonb = df.filter(~is_blank_expr(c))
            blanks = df.height - nonb.height
            nulls = df[c].is_null().sum()
            lens = nonb[c].str.len_chars().value_counts().to_dicts()
            sample = nonb[c].head(3).to_list()
            min_d = nonb[c].str.slice(0, 10).min()
            max_d = nonb[c].str.slice(0, 10).max()
            tz_z = nonb[c].str.ends_with("Z").sum()
            print(f"  {name}.{c}: blanks={blanks:,} (nulls={nulls:,}), lens={lens}, ends_with_Z={tz_z:,}, range={min_d}..{max_d}, sample={sample}")

    print("\n=== DATE ORDER ANOMALIES ===")
    p_birth = patients.select([pl.col("Id").alias("PATIENT"), pl.col("BIRTHDATE").str.slice(0, 10).alias("_bd")])
    for name, df, dcol, scol in [
        ("conditions", conditions, "START", "STOP"),
        ("medications", meds, "START", "STOP"),
        ("observations", obs, "DATE", None),
    ]:
        j = df.join(p_birth, on="PATIENT", how="inner")
        before_birth = j.filter(pl.col(dcol).str.slice(0, 10) < pl.col("_bd")).height
        invalid_dt = df.filter(~is_blank_expr(dcol) & pl.col(dcol).str.slice(0, 10).str.to_date("%Y-%m-%d", strict=False).is_null()).height
        msg = f"  {name}: event_before_birth={before_birth:,}, invalid_{dcol}={invalid_dt:,}"
        if scol:
            stop_nb = df.filter(~is_blank_expr(scol))
            stop_inv = stop_nb.filter(pl.col(scol).str.slice(0, 10).str.to_date("%Y-%m-%d", strict=False).is_null()).height
            stop_bef = stop_nb.filter(pl.col(scol).str.slice(0, 10) < pl.col(dcol).str.slice(0, 10)).height
            msg += f", invalid_{scol}={stop_inv:,}, stop_before_start={stop_bef:,}"
        print(msg)

    print("\n=== DIABETES (SNOMED 44054006 & TEXT SEARCH) ===")
    d_code = conditions.filter(pl.col("CODE") == "44054006")
    print(f"CODE==44054006: rows={d_code.height:,}, unique_patients={d_code['PATIENT'].n_unique():,}, labels={d_code['DESCRIPTION'].value_counts().to_dicts()}")
    d_text = conditions.filter(pl.col("DESCRIPTION").str.to_lowercase().str.contains("diabet"))
    print("All 'diabet' descriptions/codes:")
    print(d_text.group_by(["CODE", "DESCRIPTION"]).len().sort("len", descending=True).to_dicts())

    print("\n=== METFORMIN (TEXT SEARCH) ===")
    met = meds.filter(pl.col("DESCRIPTION").str.to_lowercase().str.contains("metformin"))
    print(f"Metformin rows={met.height:,}, unique_patients={met['PATIENT'].n_unique():,}")
    print("Distinct CODE + DESCRIPTION:")
    for r in met.group_by(["CODE", "DESCRIPTION"]).len().sort("len", descending=True).iter_rows():
        print(f"  code={r[0]} | n={r[2]:,} | {r[1]}")
    brand_met = meds.filter(pl.col("DESCRIPTION").str.to_lowercase().str.contains("glucophage|fortamet|glumetza|riomet"))
    print(f"Brand-only metformin hits: {brand_met.height:,}")
    print(f"Combo '/' metformin rows: {met.filter(pl.col('DESCRIPTION').str.contains('/')).height:,}")

    print("\n=== BLANK ENCOUNTER & MISSING CODE/DESC ===")
    for name, df in [("conditions", conditions), ("medications", meds), ("observations", obs)]:
        enc_b = is_blank_series(df, "ENCOUNTER") if "ENCOUNTER" in df.columns else -1
        code_b = is_blank_series(df, "CODE")
        desc_b = is_blank_series(df, "DESCRIPTION")
        print(f"  {name}: blank_ENCOUNTER={enc_b:,}, blank_CODE={code_b:,}, blank_DESC={desc_b:,}")

    print("\n=== HbA1c (LOINC 4548-4 & TEXT SEARCH) ===")
    a1c = obs.filter(pl.col("CODE") == "4548-4")
    print(f"CODE==4548-4: rows={a1c.height:,}, unique_patients={a1c['PATIENT'].n_unique():,}")
    print(f"  descriptions: {a1c['DESCRIPTION'].value_counts().to_dicts()}")
    print(f"  units: {a1c['UNITS'].value_counts().to_dicts()}")
    print(f"  types: {a1c['TYPE'].value_counts().to_dicts()}")
    a1c_num = a1c.with_columns(pl.col("VALUE").cast(pl.Float64, strict=False).alias("_v"))
    bad_a1c_val = a1c_num.filter(pl.col("_v").is_null()).height
    print(f"  non_numeric_VALUE: {bad_a1c_val:,}")
    if a1c_num.filter(pl.col("_v").is_not_null()).height > 0:
        vn = a1c_num.filter(pl.col("_v").is_not_null())["_v"]
        print(f"  VALUE min={vn.min()}, p50={vn.median()}, max={vn.max()}")
    a1c_text = obs.filter(pl.col("DESCRIPTION").str.to_lowercase().str.contains("a1c"))
    print("All 'a1c' CODE + DESCRIPTION + UNITS:")
    for r in a1c_text.group_by(["CODE", "DESCRIPTION", "UNITS"]).len().sort("len", descending=True).iter_rows():
        print(f"  code={r[0]} | unit={r[2]!r} | n={r[3]:,} | {r[1]}")

    print("\n=== LOINC CODES WITH MULTIPLE DISTINCT UNITS (TOP 25) ===")
    multi_u = (
        obs.group_by(["CODE", "DESCRIPTION"])
        .agg([pl.col("UNITS").n_unique().alias("n_units"), pl.col("UNITS").unique().alias("units"), pl.len().alias("n_rows")])
        .filter(pl.col("n_units") > 1)
        .sort("n_rows", descending=True)
    )
    print(f"Total LOINC codes with >1 unit string: {multi_u.height}")
    for r in multi_u.head(25).iter_rows(named=True):
        print(f"  {r['CODE']} ({r['n_rows']:,} rows): units={r['units']} | {r['DESCRIPTION']}")

    print("\n=== OBSERVATION VALUE TYPES & BLANKS ===")
    print(f"  TYPE counts: {obs['TYPE'].value_counts().to_dicts()}")
    print(f"  blank VALUE: {is_blank_series(obs, 'VALUE'):,}")
    print(f"  blank UNITS: {is_blank_series(obs, 'UNITS'):,}")

    print("\n=== CHECK KEY DUPLICATES IN CONDITIONS / MEDS / OBS ===")
    c_key_dups = conditions.height - conditions.select(["START", "STOP", "PATIENT", "CODE"]).n_unique()
    m_key_dups = meds.height - meds.select(["START", "STOP", "PATIENT", "CODE"]).n_unique()
    o_key_dups = obs.height - obs.select(["DATE", "PATIENT", "CODE", "VALUE", "UNITS"]).n_unique()
    print(f"  conditions key dups (START,STOP,PATIENT,CODE): {c_key_dups:,}")
    print(f"  medications key dups (START,STOP,PATIENT,CODE): {m_key_dups:,}")
    print(f"  observations key dups (DATE,PATIENT,CODE,VALUE,UNITS): {o_key_dups:,}")

    tz_m = meds.filter(~is_blank_expr("START") & ~pl.col("START").str.ends_with("Z"))
    print(f"  medications START not ending in Z: {tz_m.height:,} | sample={tz_m['START'].head(5).to_list()}")
    tz_o = obs.filter(~is_blank_expr("DATE") & ~pl.col("DATE").str.ends_with("Z"))
    print(f"  observations DATE not ending in Z: {tz_o.height:,} | sample={tz_o['DATE'].head(5).to_list()}")

    print("\n=== CHECK SAMPLE SAME-DAY / CLOSE-DAY METFORMIN & HBA1C ===")
    t2d_ids = conditions.filter(pl.col("CODE") == "44054006").select(pl.col("PATIENT")).unique()
    met_first = meds.filter(pl.col("DESCRIPTION").str.to_lowercase().str.contains("metformin")).group_by("PATIENT").agg(
        pl.col("START").str.slice(0, 10).min().alias("first_met_date"),
        pl.col("START").min().alias("first_met_ts"),
    )
    adult_met = patients.select(["Id", "BIRTHDATE"]).rename({"Id": "PATIENT"}).join(t2d_ids, on="PATIENT").join(met_first, on="PATIENT")
    age_expr = (
        pl.col("first_met_date").str.slice(0, 4).cast(pl.Int32)
        - pl.col("BIRTHDATE").str.slice(0, 4).cast(pl.Int32)
        - pl.when(pl.col("first_met_date").str.slice(5, 5) < pl.col("BIRTHDATE").str.slice(5, 5)).then(1).otherwise(0)
    )
    adult_met = adult_met.with_columns(age_expr.alias("age_at_met"))
    print(f"  T2D + metformin total: {adult_met.height:,}")
    print(f"  T2D + metformin age < 18: {adult_met.filter(pl.col('age_at_met') < 18).height:,}")
    print(f"  T2D + metformin age == 18: {adult_met.filter(pl.col('age_at_met') == 18).height:,}")
    print(f"  T2D + metformin age >= 18: {adult_met.filter(pl.col('age_at_met') >= 18).height:,}")

    joined = a1c_num.filter(pl.col("_v").is_not_null()).join(
        adult_met.filter(pl.col("age_at_met") >= 18), on="PATIENT", how="inner"
    ).with_columns(pl.col("DATE").str.slice(0, 10).alias("obs_day"))
    gt_day = joined.filter((pl.col("_v") > 5.7) & (pl.col("obs_day") > pl.col("first_met_date")))["PATIENT"].n_unique()
    ge_day = joined.filter((pl.col("_v") > 5.7) & (pl.col("obs_day") >= pl.col("first_met_date")))["PATIENT"].n_unique()
    gt_ts = joined.filter((pl.col("_v") > 5.7) & (pl.col("DATE") > pl.col("first_met_ts")))["PATIENT"].n_unique()
    ge_val = joined.filter((pl.col("_v") >= 5.7) & (pl.col("obs_day") > pl.col("first_met_date")))["PATIENT"].n_unique()
    print(f"  STRICT answer (day > first_met_date AND val > 5.7): {gt_day:,}")
    print(f"  Sensitivity (day >= first_met_date AND val > 5.7): {ge_day:,}")
    print(f"  Sensitivity (ts > first_met_ts AND val > 5.7):     {gt_ts:,}")
    print(f"  Sensitivity (day > first_met_date AND val >= 5.7): {ge_val:,}")


if __name__ == "__main__":
    main()
