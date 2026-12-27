"""Unit tests for privacy guarantees, HMAC stability, date shifting, and FastAPI endpoints."""

from __future__ import annotations

from pathlib import Path

from fastapi import HTTPException
from starlette.requests import Request

from clinical_platform.api import create_app
from clinical_platform.config import PipelineConfig
from clinical_platform.data_generator import generate_synthetic_cohort
from clinical_platform.pipeline import run_pipeline
from clinical_platform.privacy import compute_date_shift_days, make_pseudo_id


def _make_request(query: str = "") -> Request:
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/",
        "query_string": query.encode("utf-8"),
        "headers": [],
    }
    return Request(scope)


def test_hmac_pseudonym_stability_and_isolation() -> None:
    salt_a = b"salt-one"
    salt_b = b"salt-two"
    assert make_pseudo_id("abc-123", salt_a) == make_pseudo_id("abc-123", salt_a)
    assert make_pseudo_id("abc-123", salt_a) != make_pseudo_id("abc-124", salt_a)
    assert make_pseudo_id("abc-123", salt_a) != make_pseudo_id("abc-123", salt_b)


def test_date_shift_deterministic_within_bounds() -> None:
    salt = b"unit-test-salt"
    s1 = compute_date_shift_days("patient-1", salt, -365, -30)
    s2 = compute_date_shift_days("patient-1", salt, -365, -30)
    assert s1 == s2
    assert -365 <= s1 <= -30


def _route_map(app):
    return {r.path: r.endpoint for r in app.routes if hasattr(r, "endpoint")}


def test_fastapi_endpoints_and_suppression(tmp_path: Path) -> None:
    in_dir = tmp_path / "in"
    out_dir = tmp_path / "out"
    generate_synthetic_cohort(in_dir, n_qualifying=12, n_non_qualifying=8, include_edge_cases=True)
    run_pipeline(PipelineConfig(input_dir=in_dir, output_dir=out_dir, enable_date_shift=True))

    app = create_app(out_dir / "clinical_clean.db")
    routes = _route_map(app)

    assert routes["/health"](request=_make_request())["status"] == "ok"
    assert routes["/research-question"](request=_make_request())["patient_count"] == 12

    # Valid cohort >= 10
    assert routes["/query/diagnosis"](snomed_code="44054006", request=_make_request("snomed_code=44054006"))["patient_count"] >= 10

    # Rare condition (n = 1 < 10) MUST raise HTTP 403
    try:
        routes["/query/diagnosis"](snomed_code="99999901", request=_make_request("snomed_code=99999901"))
        raise AssertionError("Expected HTTPException 403 for rare condition")
    except HTTPException as exc:
        assert exc.status_code == 403
        assert "fewer than 10" in exc.detail.lower()

    # Zero-row query returns 0 cleanly (does not single out any individual)
    assert routes["/query/diagnosis"](snomed_code="00000000", request=_make_request("snomed_code=00000000"))["patient_count"] == 0

    # Audit & differencing endpoints respond cleanly
    assert isinstance(routes["/audit/quarantine"](request=_make_request()), list)
    assert isinstance(routes["/audit/rules"](request=_make_request()), list)
    assert "Differencing" in routes["/privacy/differencing-note"](request=_make_request())["concept"]
