"""Internal F1-to-S0 projection; no graph or clinical authority.

Only ``evaluate_and_project_gate`` is a trusted entrypoint.  It calls F1 itself;
caller-supplied receipts cannot authenticate their messages. The F1 service
owns its transaction; this module creates and closes its own clean Session.
ACADEMIC / SYNTHETIC DATA ONLY — NOT FOR CLINICAL USE.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from pydantic import Field, ValidationError
from sqlalchemy import select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool, QueuePool

from app.agents import state
from app.core.clock import parse_utc, to_utc
from app.core.errors import ApiError, ErrorCode
from app.core.policies import Principal, require_assigned_patient, require_doctor
from app.db.models import (
    Document,
    DocumentPageText,
    ExtractedFact,
    Observation,
    Patient,
    RunSelectedDocument,
    RunSelectedObservation,
    RunSourceOmission,
    User,
    UserSession,
    VerificationIssue,
    WorkflowRun,
)
from app.services.documents.storage import resolve_for_read
from app.services.p5_run_foundation import RunFoundationReceipt
from app.services.p5_run_gate import (
    RunGateOverflowRefusal,
    RunGateReceipt,
    evaluate_run_verification_gate,
)


@dataclass(frozen=True, slots=True)
class ProjectionRefusal:
    """Valid producer evidence exceeds an existing state capacity."""

    producer: Literal["f1_receipt", "p3_issues"]
    reason: Literal["collection_capacity"]
    actual_count: int
    capacity: int


class _UnboundedGateValidation(state.GateEvaluationRef):
    """Validate all F1 semantics before testing only the state list capacity."""

    issues: list[state.GateIssueRef] = Field(default_factory=list)


@dataclass(frozen=True, slots=True)
class EvidenceInconsistent:
    """A bounded error, without source contents or raw validation errors."""

    producer: Literal["f0_manifest", "f1_receipt", "p3_issues"] = "f1_receipt"
    reason: Literal["invalid_producer_evidence"] = "invalid_producer_evidence"


def _map_gate(
    receipt: RunGateReceipt,
) -> state.GateEvaluationRef | ProjectionRefusal | EvidenceInconsistent:
    """Map only locally obtained F1 output; this helper is not a trust boundary."""
    try:
        issues = [
            state.GateIssueRef(
                issue_type=state.IssueType(issue.issue_type),
                reason_code=issue.reason_code,
                document_id=issue.document_id,
                fact_ids=list(issue.fact_ids),
                message=issue.message,
            )
            for issue in receipt.issues
        ]
        validated = _UnboundedGateValidation(
            run_id=receipt.run_id,
            patient_id=receipt.patient_id,
            doctor_id=receipt.doctor_id,
            gate_version=receipt.gate_version,
            input_fingerprint_sha256=receipt.input_fingerprint_sha256,
            decision=state.GateDecision(receipt.decision),
            issues=issues,
            historical_excluded_vi002_ids=list(receipt.historical_excluded_vi002_ids),
            blocking_fact_count=receipt.blocking_fact_count,
            unavailable_reason=(
                state.GateUnavailableReason(receipt.unavailable_reason)
                if receipt.unavailable_reason is not None
                else None
            ),
            replayed=receipt.replayed,
        )
        if len(issues) > state.MAX_GATE_ISSUES:
            return ProjectionRefusal(
                producer="f1_receipt",
                reason="collection_capacity",
                actual_count=len(issues),
                capacity=state.MAX_GATE_ISSUES,
            )
        return state.GateEvaluationRef.model_validate(validated.model_dump())
    except (ValueError, ValidationError):
        return EvidenceInconsistent()


def _require_owned_engine(engine: Engine) -> None:
    """Refuse singleton or in-memory pools that could reuse a caller connection."""
    if (
        not isinstance(engine, Engine)
        or engine.dialect.name != "sqlite"
        or not isinstance(engine.pool, (QueuePool, NullPool))
        or not engine.url.database
        or engine.url.database == ":memory:"
        or engine.url.query.get("mode") == "memory"
    ):
        raise ApiError(400, ErrorCode.VALIDATION, "File-backed independent SQLite engine required.")


def evaluate_and_project_gate(
    engine: Engine,
    *,
    principal: Principal,
    run_id: str,
    validation_clock: datetime,
    upload_root: str,
) -> state.GateEvaluationRef | RunGateOverflowRefusal | ProjectionRefusal | EvidenceInconsistent:
    """Call F1 with an internally owned fresh session and project its actual output.

    F1 commits or rolls back its own transaction; no caller-owned session is
    accepted. An F1 overflow is returned unchanged. An optional persisted gate
    ID is deliberately not asserted. Any later scoped read is a separate
    snapshot and must not be represented as atomic with this invocation.
    ApiError and infrastructure errors retain their existing behavior. No
    mutable state is accepted or published incrementally.
    """
    _require_owned_engine(engine)
    with Session(engine) as db:
        result = evaluate_run_verification_gate(
            db,
            principal=principal,
            run_id=run_id,
            validation_clock=validation_clock,
            upload_root=upload_root,
        )
        if isinstance(result, RunGateOverflowRefusal):
            return result
        return _map_gate(result)


def _authorized_run(db: Session, principal: Principal, run_id: str, clock: datetime) -> WorkflowRun:
    run = db.get(WorkflowRun, run_id)
    if run is None:
        raise ApiError(404, ErrorCode.NOT_FOUND, "Run is unavailable.")
    require_doctor(principal)
    if run.doctor_id != principal.user_id:
        raise ApiError(403, ErrorCode.FORBIDDEN, "Run is unavailable to this doctor.")
    session = db.get(UserSession, principal.session_id)
    user = db.get(User, principal.user_id)
    patient = db.get(Patient, run.patient_id)
    try:
        active = (
            session is not None
            and session.user_id == principal.user_id
            and session.revoked_at is None
            and parse_utc(session.created_at) <= clock < parse_utc(session.expires_at)
        )
    except (TypeError, ValueError, AttributeError):
        active = False
    if not active or user is None or user.role != "doctor" or user.is_active != 1:
        raise ApiError(403, ErrorCode.FORBIDDEN, "An active doctor session is required.")
    if patient is None or patient.data_source != "synthetic_fixture":
        raise ApiError(403, ErrorCode.FORBIDDEN, "Synthetic patient scope is required.")
    require_assigned_patient(principal, assigned_doctor_id=patient.assigned_doctor_id)
    return run


@dataclass(frozen=True, slots=True)
class FoundationProjection:
    """A complete identity and manifest from a single scoped read snapshot."""

    identity: state.RunIdentity
    manifest: state.SelectedSourceManifest


def project_foundation(
    engine: Engine,
    *,
    principal: Principal,
    receipt: RunFoundationReceipt,
    validation_clock: datetime,
) -> FoundationProjection | EvidenceInconsistent:
    """Read a committed F0 result, without adopting the caller's F0 transaction.

    The reader starts and owns a SQLite read transaction and closes it on every
    exit. The receipt is checked against persisted rows; its provenance cannot
    be established by its dataclass type. Call only with a server-held F0 result
    after the caller has committed. This is not a runtime token.
    """
    _require_owned_engine(engine)
    if not isinstance(receipt, RunFoundationReceipt):
        raise ApiError(400, ErrorCode.VALIDATION, "Foundation receipt required.")
    try:
        clock = to_utc(validation_clock)
    except (TypeError, ValueError, AttributeError):
        raise ApiError(400, ErrorCode.VALIDATION, "Aware validation clock required.") from None
    with Session(engine) as db:
        db.connection().exec_driver_sql("BEGIN")
        run = _authorized_run(db, principal, receipt.run_id, clock)
        docs = list(
            db.scalars(
                select(RunSelectedDocument)
                .where(RunSelectedDocument.workflow_run_id == run.id)
                .order_by(RunSelectedDocument.document_id)
            )
        )
        observations = list(
            db.scalars(
                select(RunSelectedObservation)
                .where(RunSelectedObservation.workflow_run_id == run.id)
                .order_by(RunSelectedObservation.observation_id)
            )
        )
        omissions = list(
            db.scalars(
                select(RunSourceOmission)
                .where(RunSourceOmission.workflow_run_id == run.id)
                .order_by(RunSourceOmission.document_id)
            )
        )
        if not 1 <= len(docs) <= 5 or len(observations) > 20 or len(omissions) > 28:
            return EvidenceInconsistent(producer="f0_manifest", reason="invalid_producer_evidence")
        if (
            receipt.thread_id != run.id
            or receipt.patient_id != run.patient_id
            or receipt.doctor_id != run.doctor_id
            or receipt.status != run.status
            or receipt.document_ids != tuple(row.document_id for row in docs)
            or receipt.observation_ids != tuple(row.observation_id for row in observations)
            or receipt.omission_document_ids != tuple(row.document_id for row in omissions)
        ):
            return EvidenceInconsistent(producer="f0_manifest", reason="invalid_producer_evidence")
        for row in docs:
            doc = db.get(Document, row.document_id)
            if doc is None or doc.patient_id != run.patient_id or doc.sha256 != row.source_sha256:
                return EvidenceInconsistent(
                    producer="f0_manifest", reason="invalid_producer_evidence"
                )
        for row in observations:
            obs = db.get(Observation, row.observation_id)
            if (
                obs is None
                or obs.patient_id != run.patient_id
                or obs.created_at != row.observation_created_at
                or obs.trust_level != row.trust_level
                or obs.source_fact_id != row.source_fact_id
            ):
                return EvidenceInconsistent(
                    producer="f0_manifest", reason="invalid_producer_evidence"
                )
        for row in observations:
            if row.source_fact_id is not None:
                source = db.get(ExtractedFact, row.source_fact_id)
                if source is None or source.patient_id != run.patient_id:
                    return EvidenceInconsistent(
                        producer="f0_manifest", reason="invalid_producer_evidence"
                    )
        for row in omissions:
            doc = db.get(Document, row.document_id)
            issue = db.get(VerificationIssue, row.vi002_issue_id)
            if (
                doc is None
                or doc.patient_id != run.patient_id
                or doc.sha256 != row.source_sha256
                or row.doctor_id != run.doctor_id
                or issue is None
                or issue.document_id != row.document_id
                or issue.patient_id != run.patient_id
                or issue.issue_type != "VI-002"
            ):
                return EvidenceInconsistent(
                    producer="f0_manifest", reason="invalid_producer_evidence"
                )
        try:
            identity = state.RunIdentity(
                run_id=run.id,
                thread_id=run.id,
                patient_id=run.patient_id,
                doctor_id=run.doctor_id,
                workflow_version=run.workflow_version,
                state_schema_version=run.state_schema_version,
                policy_version=run.policy_version,
                mapping_version=run.mapping_version,
                as_of_utc=run.as_of_utc,
                idempotency_key=run.idempotency_key,
                started_at=run.started_at,
            )
            manifest = state.SelectedSourceManifest.build(
                document_ids=[r.document_id for r in docs],
                documents=[
                    {
                        "document_id": r.document_id,
                        "source_sha256": r.source_sha256,
                        "source_status": r.source_status,
                    }
                    for r in docs
                ],
                observation_ids=[r.observation_id for r in observations],
                observations=[
                    {
                        "observation_id": r.observation_id,
                        "trust_level": state.TrustLevel(r.trust_level),
                        "source_fact_id": r.source_fact_id,
                        "observation_created_at": r.observation_created_at,
                    }
                    for r in observations
                ],
                omission_document_ids=[r.document_id for r in omissions],
                omissions=[
                    {
                        "document_id": r.document_id,
                        "vi002_issue_id": r.vi002_issue_id,
                        "doctor_id": r.doctor_id,
                        "source_sha256": r.source_sha256,
                        "reason_code": r.reason_code,
                    }
                    for r in omissions
                ],
            )
            return FoundationProjection(identity=identity, manifest=manifest)
        except (ValueError, ValidationError):
            return EvidenceInconsistent(producer="f0_manifest", reason="invalid_producer_evidence")


_P3_REASONS = {
    "VI-001": {"unit_missing_or_unsupported"},
    "VI-002": {"fact_unverified", "multi_measurement_document"},
    "VI-003": {"date_ambiguous"},
    "VI-004": {"wrong_patient_document"},
    "VI-005": {"value_unreadable"},
    "VI-006": {"source_conflict_at_intake"},
}


def project_p3_issues(
    engine: Engine,
    *,
    principal: Principal,
    run_id: str,
    validation_clock: datetime,
    upload_root: str,
) -> tuple[state.VerificationIssue, ...] | ProjectionRefusal | EvidenceInconsistent:
    """Read selected-document open P3 issues in one owned read transaction.

    Source bytes are rechecked, but SQLite and the filesystem do not form an
    atomic snapshot. No text is copied into output or failure metadata. This
    result is not a gate evaluation or runtime token.
    """
    try:
        clock = to_utc(validation_clock)
    except (TypeError, ValueError, AttributeError):
        raise ApiError(400, ErrorCode.VALIDATION, "Aware validation clock required.") from None
    _require_owned_engine(engine)
    invalid = EvidenceInconsistent(producer="p3_issues", reason="invalid_producer_evidence")
    with Session(engine) as db:
        db.connection().exec_driver_sql("BEGIN")
        run = _authorized_run(db, principal, run_id, clock)
        selected = list(
            db.scalars(
                select(RunSelectedDocument)
                .where(RunSelectedDocument.workflow_run_id == run.id)
                .order_by(RunSelectedDocument.document_id)
            )
        )
        if not 1 <= len(selected) <= 5:
            return invalid
        output: list[state.VerificationIssue] = []
        for selection in selected:
            doc = db.get(Document, selection.document_id)
            if (
                doc is None
                or doc.patient_id != run.patient_id
                or doc.sha256 != selection.source_sha256
            ):
                return invalid
            try:
                path = resolve_for_read(doc.stored_path, upload_dir=upload_root)
                raw = path.read_bytes()
            except FileNotFoundError:
                return invalid
            if len(raw) != doc.size_bytes or hashlib.sha256(raw).hexdigest() != doc.sha256:
                return invalid
            rows = list(
                db.scalars(
                    select(VerificationIssue)
                    .where(
                        VerificationIssue.document_id == doc.id,
                        VerificationIssue.state == "open",
                    )
                    .order_by(VerificationIssue.issue_type, VerificationIssue.id)
                )
            )
            for row in rows:
                if (
                    row.patient_id != run.patient_id
                    or row.blocking != 1
                    or row.reason_code not in _P3_REASONS.get(row.issue_type, set())
                    or not row.message
                ):
                    return invalid
                try:
                    ids = json.loads(row.fact_ids) if row.fact_ids is not None else []
                except (TypeError, ValueError):
                    return invalid
                if (
                    not isinstance(ids, list)
                    or len(ids) > 8
                    or any(not isinstance(item, str) for item in ids)
                    or len(set(ids)) != len(ids)
                ):
                    return invalid
                if not ids and not (
                    row.issue_type == "VI-004"
                    or (
                        row.issue_type == "VI-002"
                        and row.reason_code == "multi_measurement_document"
                    )
                ):
                    return invalid
                evidence: list[state.ProvenanceRef] = []
                for fact_id in ids:
                    fact = db.get(ExtractedFact, fact_id)
                    if (
                        fact is None
                        or fact.patient_id != run.patient_id
                        or fact.document_id != doc.id
                    ):
                        return invalid
                    page = db.scalar(
                        select(DocumentPageText).where(
                            DocumentPageText.document_id == doc.id,
                            DocumentPageText.page_index == fact.page_index,
                        )
                    )
                    if (
                        page is None
                        or fact.extractor not in {"pypdf", "tesseract"}
                        or page.extractor != fact.extractor
                        or page.text_length != len(page.text)
                        or page.text_sha256 != hashlib.sha256(page.text.encode("utf-8")).hexdigest()
                        or not 0 <= fact.char_start < fact.char_end <= len(page.text)
                        or page.text[fact.char_start : fact.char_end] != fact.raw_text
                    ):
                        return invalid
                    try:
                        evidence.append(
                            state.ProvenanceRef(
                                kind=state.ProvenanceKind.DOCUMENT_SPAN,
                                document_id=doc.id,
                                page_index=fact.page_index,
                                char_start=fact.char_start,
                                char_end=fact.char_end,
                                extractor=state.Extractor(fact.extractor),
                            )
                        )
                    except (ValueError, ValidationError):
                        return invalid
                if not evidence:
                    try:
                        evidence.append(
                            state.ProvenanceRef(
                                kind=state.ProvenanceKind.DOCUMENT_SPAN,
                                document_id=doc.id,
                            )
                        )
                    except (ValueError, ValidationError):
                        return invalid
                try:
                    output.append(
                        state.VerificationIssue(
                            issue_id=row.id,
                            issue_type=state.IssueType(row.issue_type),
                            reason_code=row.reason_code,
                            blocking=True,
                            message=row.message,
                            document_id=doc.id,
                            fact_ids=ids,
                            evidence=evidence,
                            created_at=row.created_at,
                        )
                    )
                except (ValueError, ValidationError):
                    return invalid
        if len(output) > 20:
            return ProjectionRefusal(
                producer="p3_issues",
                reason="collection_capacity",
                actual_count=len(output),
                capacity=20,
            )
        return tuple(output)
