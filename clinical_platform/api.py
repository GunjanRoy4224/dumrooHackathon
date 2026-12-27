"""FastAPI aggregate-only query service for the Mini Clinical Data Platform.

Hardened controls:
- Rejects oversized URL query strings (> 1024 bytes -> HTTP 414) and request bodies
  (> 64 KB -> HTTP 413) at middleware level before route parsing.
- Enforces `max_length` on every query parameter.
- Strictly rejects unknown/unsupported query parameters with HTTP 400 (never silently ignores filters).
- Supports `min_age`, `max_age`, `lab_operator`, and `drug_match_mode` on `/query/cohort`.
- Enforces small-cell suppression (`n >= 10` -> HTTP 403) on all aggregate queries.
- Never returns individual patient records, identifiers, or stack traces.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from .queries import ClinicalQueryEngine, SmallCellSuppressedError

MAX_QUERY_STRING_BYTES = 1024
MAX_REQUEST_BODY_BYTES = 65_536


def _reject_unknown_params(request: Request, allowed: frozenset[str]) -> None:
    unknown = sorted(set(request.query_params.keys()) - allowed)
    if unknown:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported query parameter(s): {', '.join(unknown)}. Allowed: {sorted(allowed)}",
        )


def create_app(db_path: Path | None = None) -> FastAPI:
    resolved_db = db_path or Path(os.environ.get("CLINICAL_DB_PATH", "output/clinical_clean.db"))
    app = FastAPI(
        title="Mini Clinical Data Platform API",
        description=(
            "Privacy-preserving aggregate-only clinical query API. "
            "Refuses counts below 10, rejects oversized requests and unsupported parameters."
        ),
        version="1.1.0",
    )

    @app.middleware("http")
    async def request_guard_middleware(request: Request, call_next):
        raw_qs = request.scope.get("query_string", b"")
        if len(raw_qs) > MAX_QUERY_STRING_BYTES:
            return JSONResponse(
                status_code=414,
                content={"detail": f"Query string exceeds maximum allowed length ({MAX_QUERY_STRING_BYTES} bytes)."},
            )
        cl_header = request.headers.get("content-length")
        if cl_header:
            try:
                if int(cl_header) > MAX_REQUEST_BODY_BYTES:
                    return JSONResponse(
                        status_code=413,
                        content={"detail": f"Request body exceeds maximum allowed size ({MAX_REQUEST_BODY_BYTES} bytes)."},
                    )
            except ValueError:
                return JSONResponse(status_code=400, content={"detail": "Invalid Content-Length header."})
        return await call_next(request)

    def _engine() -> ClinicalQueryEngine:
        if not resolved_db.exists():
            raise HTTPException(
                status_code=503,
                detail=f"Clean database not found at {resolved_db}. Run the pipeline first.",
            )
        return ClinicalQueryEngine(resolved_db)

    @app.get("/health")
    def health(request: Request) -> dict[str, Any]:
        _reject_unknown_params(request, frozenset())
        return {"status": "ok", "db_exists": resolved_db.exists()}

    @app.get("/summary")
    def summary(request: Request) -> dict[str, Any]:
        _reject_unknown_params(request, frozenset())
        return _engine().get_metadata()

    @app.get("/research-question")
    def research_question(request: Request) -> dict[str, Any]:
        _reject_unknown_params(request, frozenset())
        try:
            return _engine().get_research_question()
        except SmallCellSuppressedError as exc:
            raise HTTPException(status_code=403, detail=str(exc))

    @app.get("/cohort-funnel")
    def cohort_funnel(request: Request) -> list[dict[str, Any]]:
        _reject_unknown_params(request, frozenset())
        return _engine().get_cohort_funnel()

    @app.get("/query/diagnosis")
    def query_diagnosis(
        request: Request,
        snomed_code: str = Query(..., min_length=1, max_length=64),
    ) -> dict[str, Any]:
        _reject_unknown_params(request, frozenset({"snomed_code"}))
        try:
            return _engine().count_by_diagnosis(snomed_code)
        except SmallCellSuppressedError as exc:
            raise HTTPException(status_code=403, detail=str(exc))

    @app.get("/query/drug")
    def query_drug(
        request: Request,
        generic_name: str = Query(..., min_length=1, max_length=128),
    ) -> dict[str, Any]:
        _reject_unknown_params(request, frozenset({"generic_name"}))
        try:
            return _engine().count_by_drug(generic_name)
        except SmallCellSuppressedError as exc:
            raise HTTPException(status_code=403, detail=str(exc))

    @app.get("/query/lab")
    def query_lab(
        request: Request,
        loinc_code: str = Query(..., min_length=1, max_length=64),
        operator: str = Query(">", max_length=4, pattern="^(>|>=|<|<=|=)$"),
        threshold: float = Query(...),
        unit: str | None = Query(None, max_length=32),
    ) -> dict[str, Any]:
        _reject_unknown_params(request, frozenset({"loinc_code", "operator", "threshold", "unit"}))
        try:
            return _engine().count_by_lab(loinc_code, operator, threshold, unit)
        except SmallCellSuppressedError as exc:
            raise HTTPException(status_code=403, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.get("/query/cohort")
    def query_cohort(
        request: Request,
        snomed_code: str = Query("44054006", min_length=1, max_length=64),
        generic_drug: str = Query("metformin", min_length=1, max_length=128),
        drug_match_mode: str = Query("exact", max_length=16, pattern="^(exact|contains)$"),
        loinc_code: str = Query("4548-4", min_length=1, max_length=64),
        lab_operator: str = Query(">", max_length=4, pattern="^(>|>=|<|<=|=)$"),
        lab_threshold: float = Query(5.7),
        lab_unit: str = Query("%", max_length=32),
        min_age: int = Query(18, ge=0, le=120),
        max_age: int | None = Query(None, ge=0, le=120),
        strictly_after_rx: bool = Query(True),
    ) -> dict[str, Any]:
        _reject_unknown_params(
            request,
            frozenset({
                "snomed_code",
                "generic_drug",
                "drug_match_mode",
                "loinc_code",
                "lab_operator",
                "lab_threshold",
                "lab_unit",
                "min_age",
                "max_age",
                "strictly_after_rx",
            }),
        )
        try:
            return _engine().count_cohort(
                snomed_code=snomed_code,
                generic_drug=generic_drug,
                drug_match_mode=drug_match_mode,
                loinc_code=loinc_code,
                lab_operator=lab_operator,
                lab_threshold=lab_threshold,
                lab_unit=lab_unit,
                min_age=min_age,
                max_age=max_age,
                strictly_after_rx=strictly_after_rx,
            )
        except SmallCellSuppressedError as exc:
            raise HTTPException(status_code=403, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.get("/audit/quarantine")
    def audit_quarantine(request: Request) -> list[dict[str, Any]]:
        _reject_unknown_params(request, frozenset())
        return _engine().quarantine_summary()

    @app.get("/audit/rules")
    def audit_rules(request: Request) -> list[dict[str, Any]]:
        _reject_unknown_params(request, frozenset())
        return _engine().rule_impact_summary()

    @app.get("/privacy/differencing-note")
    def differencing_note(request: Request) -> dict[str, Any]:
        _reject_unknown_params(request, frozenset())
        return _engine().demonstrate_differencing_risk()

    return app


app = create_app()
