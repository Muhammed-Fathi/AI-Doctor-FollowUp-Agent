"""Demo administration (``API_CONTRACT.md`` §2.6).

Only ``POST /api/v1/demo/reset`` exists. It is guarded inside a single SQLite
``BEGIN IMMEDIATE`` write transaction owned by :mod:`app.services.demo`:

1. the raw bearer token is extracted from ``Authorization`` before any database
   read or write and verified against live stored ``session`` and ``user`` rows
   under ``BEGIN IMMEDIATE`` (preserving the uniform ``401 E_UNAUTHENTICATED``
   contract and ``Security(bearer_scheme)`` OpenAPI metadata),
2. the live caller must hold the ``demo_admin`` role and ``DEMO_MODE`` must be
   ``true`` — otherwise ``403 E_FORBIDDEN`` or ``403 E_DEMO_MODE_REQUIRED``,
3. any persisted migration-``0008`` workflow history refuses the reset with
   ``409 E_DEMO_RESET_BLOCKED``,
4. verified SQLite lock contention returns ``503 E_DATABASE_BUSY`` with
   ``Retry-After: 1``,
5. ``DEMO_SEED_PASSWORD`` must be configured locally — otherwise a ``500`` that
   never echoes configuration.

The reset rebuilds the synthetic dataset in the database from the tracked
fixtures and keeps unrelated audit rows (appending a ``demo.reset`` row) and
every file on disk.

``GET /api/v1/demo/status`` is **not implemented** (``OQ-P2-01``): the accepted
response schema requires a drafting-provider status whose enum only admits
components introduced in P5, and answering it in P2 would assert a component that
does not exist. ``POST /api/v1/demo/seed`` does not exist in any phase; first-run
accounts are created by the local ``python -m app.services.seed`` bootstrap.
"""

from __future__ import annotations

from fastapi import APIRouter, Request, Security

from app.api.v1.auth.dependencies import (
    AppSettings,
    DbSession,
    Now,
    RequestId,
    _bearer_token,
    bearer_scheme,
)
from app.schemas.patient import DemoResetResponse
from app.services.demo import reset_demo_authenticated

router = APIRouter(
    prefix="/api/v1/demo",
    tags=["demo"],
    dependencies=[Security(bearer_scheme)],
)

ROUTE_RESET = "POST /api/v1/demo/reset"


@router.post(
    "/reset",
    response_model=DemoResetResponse,
    summary="Reset the synthetic demo dataset",
    description=(
        "Admin-only and demo-mode-only. Acquires the SQLite write lock before "
        "verifying live session authority, deletes eligible application rows, "
        "reseeds the tracked fixtures, and keeps unrelated audit rows. Refused "
        "with 409 E_DEMO_RESET_BLOCKED when any workflow history exists. Never "
        "deletes files on disk or the database file."
    ),
    responses={
        401: {"description": "Not authenticated (uniform body)"},
        403: {"description": "Not a demo admin, or demo mode is disabled"},
        409: {
            "description": ("Persisted workflow history prevents demo reset (E_DEMO_RESET_BLOCKED)")
        },
        503: {
            "description": (
                "Database temporarily busy due to SQLite lock contention "
                "(E_DATABASE_BUSY; includes Retry-After: 1)"
            ),
            "headers": {
                "Retry-After": {
                    "description": "Suggested retry delay in seconds.",
                    "schema": {"type": "string", "example": "1"},
                }
            },
        },
    },
)
def reset(
    request: Request,
    db: DbSession,
    settings: AppSettings,
    now: Now,
    request_id: RequestId,
) -> DemoResetResponse:
    """Reset the demo dataset under a locked transaction and report what loaded."""
    raw_token = _bearer_token(request)
    password = (
        settings.demo_seed_password.get_secret_value() if settings.demo_seed_password else None
    )
    outcome = reset_demo_authenticated(
        db,
        raw_token=raw_token,
        demo_mode=settings.demo_mode,
        seed_password=password,
        now=now,
        request_id=request_id,
    )
    return DemoResetResponse(
        reset_at=outcome.reset_at,
        cases_loaded=list(outcome.cases_loaded),
        disclaimer=("Synthetic demo data only. Educational use; not for clinical decisions."),
    )


__all__ = ["ROUTE_RESET", "router"]
