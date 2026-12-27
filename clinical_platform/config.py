"""Configuration and clinical terminology constants for Mini Clinical Data Platform."""

from __future__ import annotations

import os
import secrets
from dataclasses import dataclass
from pathlib import Path

# Standard clinical codes specified by the challenge (no hardcoded answers or patient IDs)
DIABETES_SNOMED_CODE = "44054006"
DIABETES_DESCRIPTION = "Diabetes"
HBA1C_LOINC_CODE = "4548-4"
HBA1C_CANONICAL_UNIT = "%"
METFORMIN_GENERIC_NAME = "metformin"

# Privacy thresholds
MIN_CELL_SIZE = 10
DEFAULT_DATE_SHIFT_MIN_DAYS = -365
DEFAULT_DATE_SHIFT_MAX_DAYS = -30  # Shift backwards so future dates aren't inadvertently created
DEFAULT_SALT_FILENAME = ".clinical_salt"

# Required CSV filenames and their required header columns
REQUIRED_FILES = {
    "patients": "patients.csv",
    "conditions": "conditions.csv",
    "medications": "medications.csv",
    "observations": "observations.csv",
}

REQUIRED_COLUMNS = {
    "patients.csv": ("Id", "BIRTHDATE"),
    "conditions.csv": ("START", "PATIENT", "CODE"),
    "medications.csv": ("START", "PATIENT", "CODE", "DESCRIPTION"),
    "observations.csv": ("DATE", "PATIENT", "CODE", "VALUE", "UNITS"),
}

# Columns considered direct PII/PHI in patients.csv (must NEVER appear in any output or log)
PATIENT_PHI_COLUMNS = (
    "SSN",
    "DRIVERS",
    "PASSPORT",
    "PREFIX",
    "FIRST",
    "LAST",
    "SUFFIX",
    "MAIDEN",
    "ADDRESS",
    "CITY",
    "STATE",
    "COUNTY",
    "ZIP",
    "LAT",
    "LON",
    "BIRTHPLACE",
    "Id",
)


@dataclass(frozen=True)
class PipelineConfig:
    """Runtime configuration for a pipeline execution."""

    input_dir: Path
    output_dir: Path
    enable_date_shift: bool = True
    salt_env_var: str = "CLINICAL_PLATFORM_SALT"
    salt_file: Path | None = None
    min_cell_size: int = MIN_CELL_SIZE
    date_shift_min_days: int = DEFAULT_DATE_SHIFT_MIN_DAYS
    date_shift_max_days: int = DEFAULT_DATE_SHIFT_MAX_DAYS
    # Reference date upper bound for impossible-date validation (calendar year ceiling)
    max_valid_year: int = 2026
    min_valid_year: int = 1880

    def get_salt(self) -> tuple[bytes, str]:
        """Resolve pseudonymization salt without hardcoding secrets.

        Priority:
          1. Explicit environment variable (`CLINICAL_PLATFORM_SALT`)
          2. Explicit `--salt-file` path
          3. Ignored local salt file `<output_dir>/.clinical_salt` (auto-created once)

        Returns (salt_bytes, salt_source_label). Never logs or returns salt plaintext.
        """
        env_val = os.environ.get(self.salt_env_var)
        if env_val:
            return env_val.encode("utf-8"), "env_var"

        target_file = self.salt_file or (self.output_dir / DEFAULT_SALT_FILENAME)
        if target_file.exists():
            raw = target_file.read_text(encoding="utf-8").strip()
            if raw:
                return raw.encode("utf-8"), "salt_file"

        # Generate and persist a random CSPRNG hex salt in the gitignored salt file
        target_file.parent.mkdir(parents=True, exist_ok=True)
        generated = secrets.token_hex(32)
        target_file.write_text(generated, encoding="utf-8")
        try:
            os.chmod(target_file, 0o600)
        except OSError:
            pass
        return generated.encode("utf-8"), "generated_salt_file"
