"""Lab measurement unit harmonization and physiological plausibility validation.

Handles canonical unit conversions (e.g., HbA1c IFCC mmol/mol -> NGSP %,
temperature degF -> degC, glucose mmol/L -> mg/dL, weight lb -> kg, height in -> cm)
and rejects incompatible or unparseable units instead of silently mixing scales.
"""

from __future__ import annotations

from dataclasses import dataclass

from .config import HBA1C_CANONICAL_UNIT, HBA1C_LOINC_CODE


@dataclass(frozen=True)
class UnitNormalizationResult:
    value: float | None
    unit: str | None
    converted: bool
    status: str  # "ok", "converted", "non_numeric", "incompatible_unit", "implausible_value"
    reason: str | None = None


def _clean_unit(unit: str | None) -> str:
    return (unit or "").strip().lower().replace("°", "deg").replace(" ", "")


def normalize_hba1c(value_raw: str | None, unit_raw: str | None) -> UnitNormalizationResult:
    """Normalize HbA1c (LOINC 4548-4) to NGSP % using standard IFCC equation.

    IFCC -> NGSP formula: HbA1c(%) = 0.09148 * HbA1c(mmol/mol) + 2.152
    Ref: National Glycohemoglobin Standardization Program (NGSP) master equation.
    """
    if value_raw is None or str(value_raw).strip() == "":
        return UnitNormalizationResult(None, None, False, "non_numeric", "blank_value")
    try:
        val = float(str(value_raw).strip())
    except ValueError:
        return UnitNormalizationResult(None, unit_raw, False, "non_numeric", "non_numeric_value")

    u = _clean_unit(unit_raw)
    if u in {"%", "percent", "pct"}:
        if not (2.0 <= val <= 25.0):
            return UnitNormalizationResult(
                None, unit_raw, False, "implausible_value", f"hba1c_out_of_range:{val}%"
            )
        return UnitNormalizationResult(round(val, 4), HBA1C_CANONICAL_UNIT, False, "ok")

    if u in {"mmol/mol", "mmol/m"}:
        pct = 0.09148 * val + 2.152
        if not (2.0 <= pct <= 25.0):
            return UnitNormalizationResult(
                None, unit_raw, False, "implausible_value", f"hba1c_converted_out_of_range:{pct:.2f}%"
            )
        return UnitNormalizationResult(
            round(pct, 4), HBA1C_CANONICAL_UNIT, True, "converted", f"ifcc_mmol_mol_to_pct:{val}->{pct:.2f}"
        )

    return UnitNormalizationResult(
        None,
        unit_raw,
        False,
        "incompatible_unit",
        f"unsupported_hba1c_unit:{unit_raw or '<blank>'}",
    )


def normalize_lab_observation(
    loinc_code: str | None, value_raw: str | None, unit_raw: str | None
) -> UnitNormalizationResult:
    """Normalize common clinical observations while keeping unknown labs untouched if numeric."""
    code = (loinc_code or "").strip()
    if code == HBA1C_LOINC_CODE:
        return normalize_hba1c(value_raw, unit_raw)

    if value_raw is None or str(value_raw).strip() == "":
        return UnitNormalizationResult(None, unit_raw, False, "non_numeric", "blank_value")
    try:
        val = float(str(value_raw).strip())
    except ValueError:
        return UnitNormalizationResult(None, unit_raw, False, "non_numeric", "non_numeric_value")

    u = _clean_unit(unit_raw)

    # Temperature (LOINC 8310-5): canonical Cel
    if code == "8310-5":
        if u in {"degf", "f", "[degf]"}:
            c = (val - 32.0) * 5.0 / 9.0
            return UnitNormalizationResult(round(c, 3), "Cel", True, "converted", "degf_to_cel")
        if u in {"cel", "c", "degc"}:
            return UnitNormalizationResult(round(val, 3), "Cel", False, "ok")
        return UnitNormalizationResult(None, unit_raw, False, "incompatible_unit", f"temp_unit:{u}")

    # Glucose (LOINC 2339-0, 2345-7): canonical mg/dL
    if code in {"2339-0", "2345-7"}:
        if u in {"mmol/l"}:
            mg = val * 18.0182
            return UnitNormalizationResult(round(mg, 2), "mg/dL", True, "converted", "mmol_l_to_mg_dl")
        if u in {"mg/dl"}:
            return UnitNormalizationResult(round(val, 2), "mg/dL", False, "ok")
        return UnitNormalizationResult(None, unit_raw, False, "incompatible_unit", f"glucose_unit:{u}")

    # Body Weight (LOINC 29463-7): canonical kg
    if code == "29463-7":
        if u in {"lb", "lbs", "[lb_av]"}:
            kg = val * 0.45359237
            return UnitNormalizationResult(round(kg, 3), "kg", True, "converted", "lb_to_kg")
        if u in {"g"}:
            return UnitNormalizationResult(round(val / 1000.0, 3), "kg", True, "converted", "g_to_kg")
        if u in {"kg"}:
            return UnitNormalizationResult(round(val, 3), "kg", False, "ok")
        return UnitNormalizationResult(None, unit_raw, False, "incompatible_unit", f"weight_unit:{u}")

    # Body Height (LOINC 8302-2): canonical cm
    if code == "8302-2":
        if u in {"in", "[in_i]", "inches"}:
            return UnitNormalizationResult(round(val * 2.54, 2), "cm", True, "converted", "in_to_cm")
        if u in {"m"}:
            return UnitNormalizationResult(round(val * 100.0, 2), "cm", True, "converted", "m_to_cm")
        if u in {"cm"}:
            return UnitNormalizationResult(round(val, 2), "cm", False, "ok")
        return UnitNormalizationResult(None, unit_raw, False, "incompatible_unit", f"height_unit:{u}")

    return UnitNormalizationResult(val, (unit_raw or "").strip() or None, False, "ok")
