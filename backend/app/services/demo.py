"""Demo administration: guarded reset and seeded-case reporting.

The reset is the most destructive operation in the MVP, so it is guarded under
a single SQLite ``BEGIN IMMEDIATE`` write transaction (``US-12``,
``THREAT_MODEL.md`` T-15, owner authorization ``OWNER-AUTHORIZE-P5-S2-B5-CORE``):

1. The caller session must have no active transaction and no staged ORM
   changes; an incompatible caller-owned transaction is rejected with ``400
   E_VALIDATION`` without committing or rolling back the caller's state.
2. Under ``BEGIN IMMEDIATE`` (and after expiring any stale identity-map state),
   a live stored ``session`` row and active ``user`` row are verified at the
   reset clock ``now`` (``created_at <= now < expires_at``, unrevoked, active).
   Direct Python callers (:func:`reset_demo`) use the same live stored-session
   verification with no synthetic-principal bypass (strategy H1a).
3. The live account must hold ``demo_admin`` and ``DEMO_MODE`` must be enabled
   locally (``NEG-12`` semantics).
4. Any persisted migration-``0008`` workflow history refuses the reset with
   ``409 E_DEMO_RESET_BLOCKED``: any row in the nine workflow/review tables
   (regardless of ``workflow_run.status``), any run-scoped ``verification_issue``
   row (``workflow_run_id IS NOT NULL``), or any workflow-scoped ``audit_event``
   row (``workflow_run_id IS NOT NULL`` or ``event_type`` starting with
   ``workflow.``, matched case-insensitively).
5. Only verified SQLite lock contention maps to ``503 E_DATABASE_BUSY`` with
   ``Retry-After: 1``. Unexpected schema or database ``OperationalError``
   failures propagate rather than being hidden.

What a reset removes: synthetic accounts, patients, encounters, observations,
sessions, check-in replay records, and synthetic document/extraction/page-text/
fact-verification/document-only ``verification_issue`` rows (when migrated).
What it keeps: unrelated audit rows (the evidence of what the demo did) and
every file on disk. It never deletes a database file, an upload, a log, or an
unrelated path.

Scope boundary: B5-core alone does not add ``BEGIN IMMEDIATE`` to
``create_run_foundation`` (F0); preventive F0 write fencing remains a separate
prerequisite (``B5_F0_FENCING=OPEN``).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import func, inspect, literal, or_, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.core.clock import parse_utc, to_utc
from app.core.enums import AuditOutcome, Role
from app.core.errors import UNAUTHENTICATED_DETAIL, ApiError, ErrorCode
from app.core.policies import Principal, require_demo_admin
from app.core.security import hash_session_token
from app.db.models import (
    AuditEvent,
    EvidenceLink,
    ReviewEvaluation,
    ReviewItem,
    RunGateBlocker,
    RunGateEvaluation,
    RunSelectedDocument,
    RunSelectedObservation,
    RunSourceOmission,
    User,
    UserSession,
    VerificationIssue,
    WorkflowRun,
)
from app.services.accounts import build_principal
from app.services.audit import EVENT_DEMO_RESET, append_audit_event
from app.services.seed import SeedConfigurationError, reset_demo_data

#: Reasons a reset can be refused, recorded when relevant.
REASON_MISSING_SEED_PASSWORD = "seed_password_not_configured"
REASON_ACTIVE_WORKFLOW = "active_workflow_run"

#: Case-insensitive prefix identifying workflow-scoped audit events.
WORKFLOW_AUDIT_EVENT_PREFIX = "workflow."

#: Neutral problem detail for ``409 E_DEMO_RESET_BLOCKED`` responses.
DEMO_RESET_BLOCKED_DETAIL = "Persisted workflow history prevents demo reset."

#: Neutral problem detail for ``503 E_DATABASE_BUSY`` responses.
DATABASE_BUSY_DETAIL = "The database is temporarily busy; retry shortly."

#: Value emitted in the ``Retry-After`` header for ``503 E_DATABASE_BUSY``.
DATABASE_BUSY_RETRY_AFTER_SECONDS = "1"

#: Exact nine migration-0008 workflow and immutable review tables whose presence
#: of any row (regardless of ``workflow_run.status``) refuses a demo reset.
WORKFLOW_HISTORY_TABLES: tuple[str, ...] = (
    "workflow_run",
    "run_selected_document",
    "run_selected_observation",
    "run_source_omission",
    "run_gate_evaluation",
    "run_gate_blocker",
    "review_item",
    "evidence_link",
    "review_evaluation",
)

_WORKFLOW_HISTORY_MODELS: tuple[type[Any], ...] = (
    WorkflowRun,
    RunSelectedDocument,
    RunSelectedObservation,
    RunSourceOmission,
    RunGateEvaluation,
    RunGateBlocker,
    ReviewItem,
    EvidenceLink,
    ReviewEvaluation,
)

# Primary SQLite result codes for lock contention (RFC / sqlite3 C API):
# 5 = SQLITE_BUSY (and extended 261/517/773), 6 = SQLITE_LOCKED (and 262).
_SQLITE_LOCK_PRIMARY_CODES: frozenset[int] = frozenset({5, 6})

# Closed set of SQLite lock-contention messages used only when the driver
# exception does not expose an integer ``sqlite_errorcode``.
_SQLITE_LOCK_MESSAGE_PREFIXES: tuple[str, ...] = (
    "database is locked",
    "database table is locked",
    "database schema is locked",
)


@dataclass(frozen=True, slots=True)
class DemoResetOutcome:
    """Result of a successful reset."""

    reset_at: datetime
    cases_loaded: tuple[str, ...]
    audit_events_retained: int


def _unauthenticated_error() -> ApiError:
    """Return the uniform ``401 E_UNAUTHENTICATED`` response error."""
    return ApiError(
        401,
        ErrorCode.UNAUTHENTICATED,
        UNAUTHENTICATED_DETAIL,
        headers={"WWW-Authenticate": "Bearer"},
    )


def _database_busy_error() -> ApiError:
    """Return the typed ``503 E_DATABASE_BUSY`` error with ``Retry-After``."""
    return ApiError(
        503,
        ErrorCode.DATABASE_BUSY,
        DATABASE_BUSY_DETAIL,
        headers={"Retry-After": DATABASE_BUSY_RETRY_AFTER_SECONDS},
    )


def _is_sqlite_lock_contention(error: OperationalError) -> bool:
    """Return ``True`` strictly for verified SQLite lock contention.

    Unexpected schema, readonly, I/O, or disk-full ``OperationalError``
    instances return ``False`` so they propagate instead of being masked as
    ``503 E_DATABASE_BUSY``.
    """
    orig = error.orig
    if orig is None:
        return False

    error_code = getattr(orig, "sqlite_errorcode", None)
    if isinstance(error_code, int) and not isinstance(error_code, bool):
        return (error_code & 0xFF) in _SQLITE_LOCK_PRIMARY_CODES

    message = str(orig).strip().lower()
    return any(message.startswith(prefix) for prefix in _SQLITE_LOCK_MESSAGE_PREFIXES)


def _normalize_clock(now: datetime) -> datetime:
    """Validate and normalise ``now`` to a timezone-aware UTC ``datetime``."""
    if not isinstance(now, datetime):
        raise ApiError(
            400,
            ErrorCode.VALIDATION,
            "Reset clock must be a timezone-aware UTC timestamp.",
        )
    try:
        return to_utc(now)
    except ValueError as error:
        raise ApiError(
            400,
            ErrorCode.VALIDATION,
            "Reset clock must be a timezone-aware UTC timestamp.",
        ) from error


def _require_clean_session(db: Session) -> None:
    """Reject caller-owned transactions or staged changes without altering them."""
    if db.in_transaction() or db.new or db.dirty or db.deleted:
        raise ApiError(
            400,
            ErrorCode.VALIDATION,
            "Demo reset requires a clean session with no active transaction.",
        )


def _validate_session_window(session: UserSession, clock: datetime) -> bool:
    """Return ``True`` when ``session`` is unrevoked and valid at ``clock``."""
    if session.revoked_at is not None:
        return False
    try:
        created_at = parse_utc(session.created_at)
        expires_at = parse_utc(session.expires_at)
    except ValueError:
        return False
    return created_at <= clock < expires_at


def _resolve_live_user(db: Session, user_id: str) -> User:
    """Fetch an active ``User`` directly from the locked transaction."""
    user = db.execute(
        select(User).where(User.id == user_id).execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if user is None or not user.is_active:
        raise _unauthenticated_error()
    try:
        Role(user.role)
    except ValueError as error:
        raise _unauthenticated_error() from error
    return user


def _authenticate_raw_token_locked(db: Session, *, raw_token: str, clock: datetime) -> Principal:
    """Validate a raw bearer token inside the already-locked reset transaction.

    Unlike :func:`app.services.accounts.resolve_session`, this performs no
    ``last_used_at`` write so refused resets leave the database completely
    unchanged and no writes happen before authority checks pass.
    """
    digest = hash_session_token(raw_token)
    session = db.execute(
        select(UserSession)
        .where(UserSession.token_sha256 == digest)
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if session is None or not _validate_session_window(session, clock):
        raise _unauthenticated_error()
    user = _resolve_live_user(db, session.user_id)
    return build_principal(user, session)


def _authenticate_principal_locked(
    db: Session, *, principal: Principal, clock: datetime
) -> Principal:
    """Re-verify a direct caller's stored session and live user under lock (H1a)."""
    session = db.execute(
        select(UserSession)
        .where(
            UserSession.id == principal.session_id,
            UserSession.user_id == principal.user_id,
        )
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if session is None or not _validate_session_window(session, clock):
        raise _unauthenticated_error()
    user = _resolve_live_user(db, session.user_id)
    live_principal = build_principal(user, session)
    if principal.role is not live_principal.role:
        raise ApiError(
            403,
            ErrorCode.FORBIDDEN,
            "You do not have permission to perform this action.",
        )
    return live_principal


def has_active_workflow_state(db: Session) -> bool:
    """Return ``True`` when persisted migration-``0008`` workflow history exists.

    Inspects the active connection (never a separate pooled connection) across:

    - all nine workflow/review tables in :data:`WORKFLOW_HISTORY_TABLES` (any
      row, regardless of ``workflow_run.status``),
    - ``verification_issue`` rows with ``workflow_run_id IS NOT NULL``
      (document-only ``NULL`` rows do not block reset), and
    - ``audit_event`` rows with ``workflow_run_id IS NOT NULL`` or
      ``lower(substr(event_type, 1, 9)) = 'workflow.'`` (unrelated P2/P3 audit
      rows are preserved and never block reset).
    """
    inspector = inspect(db.connection())
    present = set(inspector.get_table_names())

    for model in _WORKFLOW_HISTORY_MODELS:
        if model.__tablename__ in present:
            found = db.execute(select(literal(1)).select_from(model).limit(1)).first()
            if found is not None:
                return True

    if "verification_issue" in present:
        issue_columns = {col["name"] for col in inspector.get_columns("verification_issue")}
        if "workflow_run_id" in issue_columns:
            found = db.execute(
                select(literal(1)).where(VerificationIssue.workflow_run_id.is_not(None)).limit(1)
            ).first()
            if found is not None:
                return True

    if "audit_event" in present:
        audit_columns = {col["name"] for col in inspector.get_columns("audit_event")}
        predicates = []
        if "workflow_run_id" in audit_columns:
            predicates.append(AuditEvent.workflow_run_id.is_not(None))
        if "event_type" in audit_columns:
            prefix_len = len(WORKFLOW_AUDIT_EVENT_PREFIX)
            predicates.append(
                func.lower(func.substr(AuditEvent.event_type, 1, prefix_len))
                == WORKFLOW_AUDIT_EVENT_PREFIX
            )
        if predicates:
            found = db.execute(select(literal(1)).where(or_(*predicates)).limit(1)).first()
            if found is not None:
                return True

    return False


def _run_reset_transaction(
    db: Session,
    *,
    authenticate: Callable[[Session, datetime], Principal],
    demo_mode: bool,
    seed_password: str | None,
    clock: datetime,
    request_id: str,
) -> DemoResetOutcome:
    """Acquire ``BEGIN IMMEDIATE``, authenticate, check refusals, and reset."""
    _require_clean_session(db)

    try:
        conn = db.connection()
        if conn.dialect.name == "sqlite":
            conn.exec_driver_sql("BEGIN IMMEDIATE")

        # Drop cached identity-map instances so live DB state drives auth.
        db.expire_all()
        live_principal = authenticate(db, clock)
        require_demo_admin(live_principal, demo_mode=demo_mode)

        if has_active_workflow_state(db):
            raise ApiError(
                409,
                ErrorCode.DEMO_RESET_BLOCKED,
                DEMO_RESET_BLOCKED_DETAIL,
            )

        if seed_password is None or not seed_password.strip():
            # Local operator error, not a client error. No secret value is echoed.
            raise ApiError(
                500,
                ErrorCode.INTERNAL,
                "Demo seeding requires DEMO_SEED_PASSWORD to be configured locally.",
            )

        retained = int(db.execute(select(func.count()).select_from(AuditEvent)).scalar_one())
        try:
            result = reset_demo_data(db, password=seed_password, now=clock)
        except SeedConfigurationError as error:
            raise ApiError(500, ErrorCode.INTERNAL, "Demo fixtures could not be loaded.") from error

        append_audit_event(
            db,
            event_type=EVENT_DEMO_RESET,
            actor_type=live_principal.actor_type,
            actor_id=live_principal.user_id,
            outcome=AuditOutcome.OK,
            request_id=request_id,
            now=clock,
            subject_type="demo",
            subject_id=None,
            detail_fragments=(
                f"cases={','.join(result.cases_loaded)}",
                f"audit_retained={retained}",
            ),
        )
        db.flush()
        db.commit()
    except OperationalError as error:
        db.rollback()
        if _is_sqlite_lock_contention(error):
            raise _database_busy_error() from error
        raise
    except Exception:
        db.rollback()
        raise

    return DemoResetOutcome(
        reset_at=clock,
        cases_loaded=result.cases_loaded,
        audit_events_retained=retained,
    )


def reset_demo_authenticated(
    db: Session,
    *,
    raw_token: str,
    demo_mode: bool,
    seed_password: str | None,
    now: datetime,
    request_id: str,
) -> DemoResetOutcome:
    """Authenticate a bearer token under ``BEGIN IMMEDIATE`` and reset demo data.

    Raises:
        ApiError: ``400 E_VALIDATION`` for an invalid clock or active caller
            transaction (without altering caller transaction state), ``401
            E_UNAUTHENTICATED`` (uniform body + ``WWW-Authenticate: Bearer``)
            for missing/invalid/revoked/expired sessions or inactive users,
            ``403 E_FORBIDDEN`` for non-admin accounts, ``403
            E_DEMO_MODE_REQUIRED`` when demo mode is off, ``409
            E_DEMO_RESET_BLOCKED`` when any workflow history exists, ``500
            E_INTERNAL`` when ``DEMO_SEED_PASSWORD`` is missing or fixtures
            fail to load, or ``503 E_DATABASE_BUSY`` (with ``Retry-After: 1``)
            strictly on verified SQLite lock contention.
    """
    token = raw_token.strip() if isinstance(raw_token, str) else ""
    if not token:
        raise _unauthenticated_error()
    clock = _normalize_clock(now)
    return _run_reset_transaction(
        db,
        authenticate=lambda session_db, check_time: _authenticate_raw_token_locked(
            session_db, raw_token=token, clock=check_time
        ),
        demo_mode=demo_mode,
        seed_password=seed_password,
        clock=clock,
        request_id=request_id,
    )


def reset_demo(
    db: Session,
    *,
    principal: Principal,
    demo_mode: bool,
    seed_password: str | None,
    now: datetime,
    request_id: str,
) -> DemoResetOutcome:
    """Reset the synthetic demo dataset for a direct Python caller (H1a).

    Requires a clean session and re-validates the caller's live stored
    ``session`` and ``user`` rows inside ``BEGIN IMMEDIATE``; synthetic
    principals without a valid stored session are rejected with ``401
    E_UNAUTHENTICATED``.
    """
    if (
        not isinstance(principal, Principal)
        or not isinstance(principal.session_id, str)
        or not principal.session_id.strip()
        or not isinstance(principal.user_id, str)
        or not principal.user_id.strip()
    ):
        raise _unauthenticated_error()
    clock = _normalize_clock(now)
    return _run_reset_transaction(
        db,
        authenticate=lambda session_db, check_time: _authenticate_principal_locked(
            session_db, principal=principal, clock=check_time
        ),
        demo_mode=demo_mode,
        seed_password=seed_password,
        clock=clock,
        request_id=request_id,
    )


__all__ = [
    "DATABASE_BUSY_DETAIL",
    "DATABASE_BUSY_RETRY_AFTER_SECONDS",
    "DEMO_RESET_BLOCKED_DETAIL",
    "REASON_ACTIVE_WORKFLOW",
    "REASON_MISSING_SEED_PASSWORD",
    "WORKFLOW_AUDIT_EVENT_PREFIX",
    "WORKFLOW_HISTORY_TABLES",
    "DemoResetOutcome",
    "has_active_workflow_state",
    "reset_demo",
    "reset_demo_authenticated",
]
