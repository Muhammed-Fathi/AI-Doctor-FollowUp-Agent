"""P5-F1 synthetic evidence-gate integration tests; never clinical verification."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError, asdict, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier

import pytest
from alembic import command
from sqlalchemy import event, func, inspect, select, text
from sqlalchemy.exc import DatabaseError
from sqlalchemy.orm import Session

from app.core.enums import Role
from app.core.errors import ApiError, ErrorCode
from app.core.paths import REPO_ROOT
from app.core.policies import Principal
from app.db.models import (
    Document,
    ExtractedFact,
    FactVerification,
    Observation,
    Patient,
    RunGateBlocker,
    RunGateEvaluation,
    User,
    UserSession,
    VerificationIssue,
    WorkflowRun,
)
from app.services.p4_rb3_review_persistence import persist_run_review_items
from app.services.p4_recovery_selection_candidate import CandidateDoctorOmission
from app.services.p4_run_bound_preview import build_p4_run_bound_review_input_preview
from app.services.p5_evidence_bridge import build_run_evaluable_review_evidence
from app.services.p5_run_foundation import create_run_foundation
from app.services.p5_run_gate import (
    RunGateOverflowRefusal,
    RunGateReceipt,
    evaluate_run_verification_gate,
    inspect_current_run_gate_locked,
)
from app.services.seed import seed_demo_data

CLOCK = datetime(2026, 11, 14, 12, tzinfo=UTC)
#: Live authentication clock injected into F0 (``F0-C``), distinct from the
#: historical evaluation clock ``CLOCK``.
AUTH_CLOCK = CLOCK + timedelta(minutes=10)


def _clean_boundary(db: Session) -> None:
    """Deliberately end a fixture read transaction before calling F0 (``F0-A``).

    F0 acquires SQLite's writer lock itself, so it refuses a session that
    already holds a transaction (including a read-autobegin transaction from a
    fixture ``SELECT``). Pending fixture writes are asserted absent, never
    flushed; only a read transaction is ended here.
    """
    assert not (db.new or db.dirty or db.deleted), "setup left pending ORM changes"
    if db.in_transaction():
        db.rollback()


AT = "2026-06-14T08:00:00Z"
REASON = "selected_separate_recovery_source"


@pytest.fixture()
def scoped(engine):
    with Session(engine) as db:
        seed_phrase = "-".join(("synthetic", "f1", "fixture", "only"))
        seed_demo_data(db, password=seed_phrase, now=CLOCK, iterations=1000)
        db.commit()
        patient = db.execute(
            select(Patient).where(Patient.external_ref == "DEMO-A-001")
        ).scalar_one()
        user = db.execute(select(User).where(User.username == "demo_doctor")).scalar_one()
        session = UserSession(
            id="a1111111-1111-4111-8111-111111111111",
            user_id=user.id,
            token_sha256=hashlib.sha256(b"f1-synthetic-session").hexdigest(),
            created_at="2026-11-01T00:00:00Z",
            expires_at="2026-12-01T00:00:00Z",
        )
        db.add(session)
        db.commit()
        doctor = Principal(
            user_id=user.id,
            username=user.username,
            display_name=user.display_name,
            role=Role(user.role),
            patient_id=user.patient_id,
            session_id=session.id,
        )
        yield db, patient.id, doctor


def _doc(
    db: Session,
    patient_id: str,
    root: Path,
    label: str,
    *,
    parent: Document | None = None,
    rejected: bool = False,
) -> Document:
    patient = db.get(Patient, patient_id)
    assert patient is not None
    raw = f"F1 synthetic PDF fixture {label}".encode()
    name = f"synthetic-{label}.pdf"
    (root / name).write_bytes(raw)
    doc = Document(
        patient_id=patient_id,
        uploaded_by_user_id=patient.assigned_doctor_id,
        original_filename=name,
        stored_path=name,
        mime_type="application/pdf",
        sha256=hashlib.sha256(raw).hexdigest(),
        size_bytes=len(raw),
        extraction_status="failed" if rejected else "verified",
        failure_code="measurement_rejected" if rejected else None,
        document_patient_ref=patient.external_ref,
        document_patient_refs=f'["{patient.external_ref}"]',
        uploaded_at=AT,
        recovered_from_document_id=parent.id if parent else None,
    )
    db.add(doc)
    db.flush()
    fields = (
        ("report_date", "2026-06-14", None),
        ("test_name", "glucose", None),
        ("value", "105", "mg/dL"),
        ("unit", "mg/dL", None),
    )
    for field, value, unit in fields:
        fact = ExtractedFact(
            document_id=doc.id,
            patient_id=patient_id,
            field_name=field,
            raw_text=value,
            normalized_value=value,
            unit=unit,
            page_index=0,
            char_start=0,
            char_end=len(value),
            verification_status="rejected" if rejected else "verified",
            created_at=AT,
        )
        db.add(fact)
        db.flush()
        db.add(
            FactVerification(
                fact_id=fact.id,
                decision="rejected" if rejected else "verified",
                verified_by_user_id=patient.assigned_doctor_id,
                decided_at=AT,
            )
        )
    if rejected:
        db.add(
            VerificationIssue(
                patient_id=patient_id,
                document_id=doc.id,
                issue_type="VI-002",
                reason_code="fact_unverified",
                fact_ids="[]",
                blocking=1,
                message="Synthetic source rejected.",
                state="open",
                created_at=AT,
            )
        )
    db.commit()
    return doc


def _start(
    db: Session,
    patient_id: str,
    doctor: Principal,
    document_id: str,
    *,
    omissions: tuple[CandidateDoctorOmission, ...] = (),
    observation_ids: tuple[str, ...] = (),
) -> str:
    _clean_boundary(db)
    started = create_run_foundation(
        db,
        principal=doctor,
        patient_id=patient_id,
        document_ids=(document_id,),
        observation_ids=observation_ids,
        omissions=omissions,
        client_request_id="f1-start-synthetic",
        as_of_utc=CLOCK,
        auth_clock=lambda: AUTH_CLOCK,
    )
    db.commit()
    return started.run_id


def _gate(engine, doctor: Principal, run_id: str, root: Path):
    with Session(engine) as db:
        return evaluate_run_verification_gate(
            db,
            principal=doctor,
            run_id=run_id,
            validation_clock=CLOCK,
            upload_root=str(root),
        )


def test_run_gate_proceed_is_durable_but_not_runtime_evaluable(scoped, tmp_path, engine):
    db, patient_id, doctor = scoped
    doc = _doc(db, patient_id, tmp_path, "clear")
    run_id = _start(db, patient_id, doctor, doc.id)
    first = _gate(engine, doctor, run_id, tmp_path)
    assert first.decision == "proceed"
    assert first.issues == ()
    assert first.runtime_evaluable is False
    assert first.gate_evaluated is True
    assert first.replayed is False
    second = _gate(engine, doctor, run_id, tmp_path)
    assert second.decision == "proceed" and second.replayed
    assert second.input_fingerprint_sha256 == first.input_fingerprint_sha256
    db.expire_all()
    assert db.get(WorkflowRun, run_id).status == "queued"
    assert db.scalar(select(func.count()).select_from(RunGateEvaluation)) == 1
    assert db.scalar(select(func.count()).select_from(RunGateBlocker)) == 0


def test_missing_actual_source_is_never_a_pass(scoped, tmp_path, engine):
    db, patient_id, doctor = scoped
    doc = _doc(db, patient_id, tmp_path, "missing")
    run_id = _start(db, patient_id, doctor, doc.id)
    (tmp_path / doc.stored_path).unlink()
    result = _gate(engine, doctor, run_id, tmp_path)
    assert result.decision == "unavailable"
    assert result.unavailable_reason == "source_bytes_unavailable"
    assert result.runtime_evaluable is False


def test_selected_unverified_fact_blocks_even_if_original_run_queued(scoped, tmp_path, engine):
    db, patient_id, doctor = scoped
    doc = _doc(db, patient_id, tmp_path, "pending")
    run_id = _start(db, patient_id, doctor, doc.id)
    fact = db.execute(
        select(ExtractedFact).where(
            ExtractedFact.document_id == doc.id, ExtractedFact.field_name == "value"
        )
    ).scalar_one()
    fact.verification_status = "pending"
    db.commit()
    result = _gate(engine, doctor, run_id, tmp_path)
    assert result.decision == "halt"
    assert any(issue.issue_type == "VI-002" for issue in result.issues)
    assert db.get(WorkflowRun, run_id).status == "queued"


def test_source_byte_drift_invalidates_old_proceed_receipt(scoped, tmp_path, engine):
    db, patient_id, doctor = scoped
    doc = _doc(db, patient_id, tmp_path, "source-drift")
    run_id = _start(db, patient_id, doctor, doc.id)
    assert _gate(engine, doctor, run_id, tmp_path).decision == "proceed"
    (tmp_path / doc.stored_path).write_bytes(b"tampered")
    result = _gate(engine, doctor, run_id, tmp_path)
    assert result.decision == "unavailable"
    assert result.input_fingerprint_sha256 != ""
    assert not result.replayed


def test_historical_vi002_stays_open_with_audited_recovery(scoped, tmp_path, engine):
    db, patient_id, doctor = scoped
    original = _doc(db, patient_id, tmp_path, "terminal", rejected=True)
    recovered = _doc(db, patient_id, tmp_path, "recovered", parent=original)
    omission = CandidateDoctorOmission(terminal_document_id=original.id, reason_code=REASON)
    run_id = _start(db, patient_id, doctor, recovered.id, omissions=(omission,))
    result = _gate(engine, doctor, run_id, tmp_path)
    assert result.decision == "proceed"
    historical = db.execute(
        select(VerificationIssue).where(VerificationIssue.document_id == original.id)
    ).scalar_one()
    assert historical.state == "open"
    assert result.historical_excluded_vi002_ids == (historical.id,)


def test_selected_self_reported_observation_keeps_its_label(scoped, tmp_path, engine):
    db, patient_id, doctor = scoped
    doc = _doc(db, patient_id, tmp_path, "checkin")
    obs = (
        db.execute(select(Observation).where(Observation.patient_id == patient_id))
        .scalars()
        .first()
    )
    assert obs is not None
    run_id = _start(db, patient_id, doctor, doc.id, observation_ids=(obs.id,))
    result = _gate(engine, doctor, run_id, tmp_path)
    assert result.decision in {"proceed", "halt"}
    assert result.unavailable_reason is None
    db.expire_all()
    assert db.get(Observation, obs.id).trust_level == obs.trust_level


def test_revoked_stored_doctor_session_denies_without_gate_rows(scoped, tmp_path, engine):
    db, patient_id, doctor = scoped
    doc = _doc(db, patient_id, tmp_path, "revocation")
    run_id = _start(db, patient_id, doctor, doc.id)
    session = db.get(UserSession, doctor.session_id)
    session.revoked_at = "2026-11-14T12:00:00Z"
    db.commit()
    with pytest.raises(ApiError):
        _gate(engine, doctor, run_id, tmp_path)
    assert db.scalar(select(func.count()).select_from(RunGateEvaluation)) == 0


def test_gate_tables_and_triggers_are_enforced_by_sqlite(scoped, tmp_path, engine):
    db, patient_id, doctor = scoped
    doc = _doc(db, patient_id, tmp_path, "immutable-gate")
    run_id = _start(db, patient_id, doctor, doc.id)
    _gate(engine, doctor, run_id, tmp_path)
    with pytest.raises(DatabaseError):
        db.execute(text("DELETE FROM run_gate_evaluation"))
    db.rollback()
    assert db.scalar(select(func.count()).select_from(RunGateEvaluation)) == 1


def test_p5_f1_schema_empty_downgrade_and_reupgrade(alembic_config, sqlite_url):
    from app.db.session import create_db_engine

    command.upgrade(alembic_config, "head")
    eng = create_db_engine(sqlite_url)
    try:
        tables = set(inspect(eng).get_table_names())
        assert {"run_gate_evaluation", "run_gate_blocker"} <= tables
        assert any(
            fk["referred_table"] == "workflow_run"
            for fk in inspect(eng).get_foreign_keys("run_gate_evaluation")
        )
    finally:
        eng.dispose()
    command.downgrade(alembic_config, "0006_p5_run_foundation")
    eng = create_db_engine(sqlite_url)
    try:
        assert "run_gate_evaluation" not in inspect(eng).get_table_names()
    finally:
        eng.dispose()
    command.upgrade(alembic_config, "head")


@pytest.mark.parametrize(
    ("changed", "expected"),
    [
        ("missing_unit", "VI-001"),
        ("missing_date", "VI-003"),
        ("wrong_patient_reference", "VI-004"),
        ("low_confidence", "VI-005"),
    ],
)
def test_vi_001_003_004_005_recomputed_from_selected_source(
    scoped, tmp_path, engine, changed: str, expected: str
):
    db, patient_id, doctor = scoped
    doc = _doc(db, patient_id, tmp_path, f"vi-{changed}")
    run_id = _start(db, patient_id, doctor, doc.id)
    if changed == "wrong_patient_reference":
        doc.document_patient_ref = "DEMO-B-001"
    else:
        field = "report_date" if changed == "missing_date" else "value"
        fact = db.execute(
            select(ExtractedFact).where(
                ExtractedFact.document_id == doc.id, ExtractedFact.field_name == field
            )
        ).scalar_one()
        if changed == "missing_unit":
            fact.unit = None
        elif changed == "missing_date":
            fact.normalized_value = None
        else:
            fact.quality_flags = '["low_confidence"]'
    db.commit()
    result = _gate(engine, doctor, run_id, tmp_path)
    assert result.decision == "halt"
    assert expected in {issue.issue_type for issue in result.issues}
    assert not result.runtime_evaluable


def _conflicting_checkin(db: Session, patient_id: str):
    db.add(
        Observation(
            patient_id=patient_id,
            measure_type="glucose",
            value=106,
            unit="mg/dL",
            measured_at="2026-06-14T00:00:00Z",
            source="seed_fixture",
            validation="ok",
            trust_level="self_reported_validated",
            created_at=AT,
        )
    )
    db.commit()


def test_vi006_conflict_recomputed_against_current_stored_history(scoped, tmp_path, engine):
    db, patient_id, doctor = scoped
    doc = _doc(db, patient_id, tmp_path, "vi-conflict")
    run_id = _start(db, patient_id, doctor, doc.id)
    _conflicting_checkin(db, patient_id)
    result = _gate(engine, doctor, run_id, tmp_path)
    assert result.decision == "halt"
    assert any(issue.issue_type == "VI-006" for issue in result.issues)


def test_new_history_conflict_invalidates_prior_matching_proceed(scoped, tmp_path, engine):
    db, patient_id, doctor = scoped
    doc = _doc(db, patient_id, tmp_path, "new-history-conflict")
    run_id = _start(db, patient_id, doctor, doc.id)
    prior = _gate(engine, doctor, run_id, tmp_path)
    assert prior.decision == "proceed"
    _conflicting_checkin(db, patient_id)
    later = _gate(engine, doctor, run_id, tmp_path)
    assert later.decision == "halt"
    assert not later.replayed
    assert later.input_fingerprint_sha256 != prior.input_fingerprint_sha256


def test_verified_multimeasurement_document_is_not_promoted(scoped, tmp_path, engine):
    db, patient_id, doctor = scoped
    doc = _doc(db, patient_id, tmp_path, "multimeasurement")
    run_id = _start(db, patient_id, doctor, doc.id)
    fact = ExtractedFact(
        document_id=doc.id,
        patient_id=patient_id,
        field_name="value",
        raw_text="110",
        normalized_value="110",
        unit="mg/dL",
        page_index=0,
        char_start=0,
        char_end=3,
        verification_status="verified",
        created_at=AT,
    )
    db.add(fact)
    db.flush()
    db.add(
        FactVerification(
            fact_id=fact.id,
            decision="verified",
            verified_by_user_id=doctor.user_id,
            decided_at=AT,
        )
    )
    db.commit()
    result = _gate(engine, doctor, run_id, tmp_path)
    assert result.decision == "halt"
    assert any(
        issue.issue_type == "VI-002" and issue.reason_code == "multi_measurement_document"
        for issue in result.issues
    )


def test_mutated_selected_observation_is_not_silently_dropped(scoped, tmp_path, engine):
    db, patient_id, doctor = scoped
    doc = _doc(db, patient_id, tmp_path, "rejected-observation")
    obs = (
        db.execute(select(Observation).where(Observation.patient_id == patient_id))
        .scalars()
        .first()
    )
    assert obs is not None
    run_id = _start(db, patient_id, doctor, doc.id, observation_ids=(obs.id,))
    obs.validation = "rejected"
    db.commit()
    result = _gate(engine, doctor, run_id, tmp_path)
    assert result.decision == "unavailable"
    assert result.unavailable_reason == "selected_observation_inadmissible"


def test_reassigned_patient_denied_before_any_gate_evidence(scoped, tmp_path, engine):
    db, patient_id, doctor = scoped
    doc = _doc(db, patient_id, tmp_path, "reassignment")
    run_id = _start(db, patient_id, doctor, doc.id)
    patient = db.get(Patient, patient_id)
    other = db.execute(select(User).where(User.username == "demo_doctor_unassigned")).scalar_one()
    patient.assigned_doctor_id = other.id
    db.commit()
    with pytest.raises(ApiError):
        _gate(engine, doctor, run_id, tmp_path)
    assert db.scalar(select(func.count()).select_from(RunGateEvaluation)) == 0


def test_gate_evidence_update_is_rejected_at_database_layer(scoped, tmp_path, engine):
    db, patient_id, doctor = scoped
    doc = _doc(db, patient_id, tmp_path, "gate-update")
    run_id = _start(db, patient_id, doctor, doc.id)
    _gate(engine, doctor, run_id, tmp_path)
    with pytest.raises(DatabaseError):
        db.execute(text("UPDATE run_gate_evaluation SET decision='halt'"))
    db.rollback()
    assert db.scalar(select(func.count()).select_from(RunGateEvaluation)) == 1


def test_alembic_smoke_retains_all_historical_states(alembic_config, sqlite_url: str):
    """The exact 0007 smoke, 0006 F0 and P3/P2/P1 states are all enforced."""
    smoke = REPO_ROOT / "scripts" / "python" / "check_alembic_smoke.py"
    database = sqlite_url.removeprefix("sqlite:///")
    revisions = [
        ("head", "head"),
        ("0006_p5_run_foundation", "p5_f0"),
        ("0005_p3_ocr_provenance", "p3_stage1"),
        ("0004_p3_rejection_recovery", "p3_recovery"),
        ("0003_p3_documents", "p3"),
        ("0002_p2_patient_domain", "p2"),
        ("0001_p1_baseline", "p1"),
        ("base", "base"),
    ]
    command.upgrade(alembic_config, "head")
    for revision, state in revisions:
        if revision != "head":
            command.downgrade(alembic_config, revision)
        completed = subprocess.run(
            [sys.executable, str(smoke), database, "--state", state],
            capture_output=True,
            text=True,
            check=False,
            cwd=REPO_ROOT,
        )
        assert completed.returncode == 0, (
            state,
            completed.stdout[-1500:],
            completed.stderr[-1500:],
        )


def test_provenance_raw_text_change_invalidates_previous_gate_fingerprint(scoped, tmp_path, engine):
    db, patient_id, doctor = scoped
    doc = _doc(db, patient_id, tmp_path, "raw-source-change")
    run_id = _start(db, patient_id, doctor, doc.id)
    earlier = _gate(engine, doctor, run_id, tmp_path)
    assert earlier.decision == "proceed"

    fact = db.execute(
        select(ExtractedFact).where(
            ExtractedFact.document_id == doc.id,
            ExtractedFact.field_name == "value",
        )
    ).scalar_one()
    fact.raw_text = "106"
    db.commit()

    later = _gate(engine, doctor, run_id, tmp_path)
    assert later.input_fingerprint_sha256 != earlier.input_fingerprint_sha256
    assert not later.replayed
    assert not later.runtime_evaluable


def test_unknown_quality_flag_fails_closed(scoped, tmp_path, engine):
    db, patient_id, doctor = scoped
    doc = _doc(db, patient_id, tmp_path, "invalid-quality-flag")
    run_id = _start(db, patient_id, doctor, doc.id)
    fact = db.execute(
        select(ExtractedFact).where(
            ExtractedFact.document_id == doc.id,
            ExtractedFact.field_name == "value",
        )
    ).scalar_one()
    fact.quality_flags = '["unsupported_future_quality_flag"]'
    db.commit()

    result = _gate(engine, doctor, run_id, tmp_path)
    assert result.decision == "unavailable"
    assert result.unavailable_reason == "invalid_quality_flags"
    assert not result.runtime_evaluable


def test_replay_rejects_forged_additional_gate_blocker(scoped, tmp_path, engine):
    db, patient_id, doctor = scoped
    doc = _doc(db, patient_id, tmp_path, "forged-gate-blocker")
    run_id = _start(db, patient_id, doctor, doc.id)
    earlier = _gate(engine, doctor, run_id, tmp_path)
    assert earlier.decision == "proceed"

    evaluation = db.execute(
        select(RunGateEvaluation).where(RunGateEvaluation.workflow_run_id == run_id)
    ).scalar_one()
    db.add(
        RunGateBlocker(
            gate_evaluation_id=evaluation.id,
            issue_type="VI-002",
            reason_code="fact_unverified",
            document_id=doc.id,
            fact_ids="[]",
        )
    )
    db.commit()

    with pytest.raises(ApiError):
        _gate(engine, doctor, run_id, tmp_path)
    assert db.scalar(select(func.count()).select_from(RunGateEvaluation)) == 1


def test_concurrent_gate_attempts_create_one_durable_evaluation(scoped, tmp_path, engine):
    db, patient_id, doctor = scoped
    doc = _doc(db, patient_id, tmp_path, "concurrent-gate")
    run_id = _start(db, patient_id, doctor, doc.id)
    barrier = Barrier(2, timeout=10)

    def evaluate_once():
        barrier.wait()
        return _gate(engine, doctor, run_id, tmp_path)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first_future = pool.submit(evaluate_once)
        second_future = pool.submit(evaluate_once)
        first, second = first_future.result(), second_future.result()

    assert [first.decision, second.decision] == ["proceed", "proceed"]
    assert sorted([first.replayed, second.replayed]) == [False, True]
    assert first.input_fingerprint_sha256 == second.input_fingerprint_sha256
    db.expire_all()
    assert db.scalar(select(func.count()).select_from(RunGateEvaluation)) == 1


# P5-S2-B1-A-prime: real migrated F0 manifests, then synthetic source drift.
# No evaluator/count/limit mock: the second conflict pass adds a fact from a
# document skipped by the first pass's existing total-selected-fact bound.
def _b1_blocking_snapshot(scoped, root: Path, *, count: int, prior_gate: bool = False):
    db, patient_id, doctor = scoped
    documents = sorted(
        (_doc(db, patient_id, root, label) for label in ("b1-a", "b1-b")),
        key=lambda doc: doc.id,
    )
    document_ids = tuple(doc.id for doc in documents)
    _clean_boundary(db)
    started = create_run_foundation(
        db,
        principal=doctor,
        patient_id=patient_id,
        document_ids=document_ids,
        observation_ids=(),
        omissions=(),
        client_request_id="b1-synthetic-start",
        as_of_utc=CLOCK,
        auth_clock=lambda: AUTH_CLOCK,
    )
    db.commit()
    if prior_gate:
        prior = _gate(db.get_bind(), doctor, started.run_id, root)
        assert isinstance(prior, RunGateReceipt) and prior.decision == "proceed"
    first, second = documents
    facts = list(db.scalars(select(ExtractedFact).where(ExtractedFact.document_id == first.id)))
    for fact in facts:
        fact.verification_status = "pending"
    for _ in range(count - 1 - len(facts)):
        fact = ExtractedFact(
            document_id=first.id,
            patient_id=patient_id,
            field_name="unit",
            raw_text="mg/dL",
            normalized_value="mg/dL",
            page_index=0,
            char_start=0,
            char_end=5,
            verification_status="pending",
            created_at=AT,
        )
        db.add(fact)
        facts.append(fact)
    # Multiple issue identities intentionally share the same fact identity.
    facts[0].quality_flags = '["ambiguous_date", "low_confidence"]'
    if count == 37:
        # A legitimate unavailable snapshot within the persisted count range.
        facts[1].quality_flags = '["unsupported_future_quality_flag"]'
    _conflicting_checkin(db, patient_id)
    db.commit()
    conflict_fact = db.scalar(
        select(ExtractedFact.id).where(
            ExtractedFact.document_id == second.id, ExtractedFact.field_name == "value"
        )
    )
    return started.run_id, frozenset([fact.id for fact in facts] + [conflict_fact])


def _b1_counts(engine) -> dict[str, int]:
    """All durable tables, including gate/blocker/audit and downstream rows."""
    with engine.connect() as connection:
        return {
            name: connection.exec_driver_sql(f'SELECT count(*) FROM "{name}"').scalar_one()
            for name in sorted(inspect(connection).get_table_names())
        }


@pytest.mark.parametrize("count", [37, 40])
def test_b1_legal_historical_unavailable_replay(scoped, tmp_path, engine, count):
    """B1 history: also executed against exact accepted pre-change service."""
    run_id, expected_facts = _b1_blocking_snapshot(scoped, tmp_path, count=count)
    doctor = scoped[2]
    first = _gate(engine, doctor, run_id, tmp_path)
    assert first.decision == "unavailable"
    assert first.unavailable_reason == (
        "invalid_quality_flags" if count == 37 else "too_many_selected_facts"
    )
    assert first.blocking_fact_count == count
    assert {fact for issue in first.issues for fact in issue.fact_ids} == expected_facts
    assert first.issues == tuple(sorted(first.issues))
    assert len([fact for issue in first.issues for fact in issue.fact_ids]) > count
    before = _b1_counts(engine)
    replay = _gate(engine, doctor, run_id, tmp_path)
    assert replay.replayed is True
    assert replay == replace(first, replayed=True)
    assert _b1_counts(engine) == before
    with Session(engine) as db:
        persisted = db.scalar(select(RunGateEvaluation))
        assert persisted.blocking_fact_count == count
        assert persisted.unavailable_reason == first.unavailable_reason
        assert persisted.gate_version == first.gate_version == "1.0.0"


def test_b1_exact_40_persists_without_clamping_or_blocker_truncation(scoped, tmp_path, engine):
    run_id, expected_facts = _b1_blocking_snapshot(scoped, tmp_path, count=40)
    receipt = _gate(engine, scoped[2], run_id, tmp_path)
    assert receipt.blocking_fact_count == 40
    assert receipt.unavailable_reason == "too_many_selected_facts"
    assert {fact for issue in receipt.issues for fact in issue.fact_ids} == expected_facts
    with Session(engine) as db:
        blockers = list(db.scalars(select(RunGateBlocker)))
        assert len(blockers) == len(receipt.issues)
        assert db.scalar(select(func.count()).select_from(RunGateEvaluation)) == 1


def test_b1_document_only_blocker_does_not_count_as_a_fact(scoped, tmp_path, engine):
    db, patient_id, doctor = scoped
    doc = _doc(db, patient_id, tmp_path, "b1-document-only")
    run_id = _start(db, patient_id, doctor, doc.id)
    doc.document_patient_ref = "DEMO-B-001"
    db.commit()
    receipt = _gate(engine, doctor, run_id, tmp_path)
    assert receipt.blocking_fact_count == 0
    assert receipt.issues
    assert all(issue.fact_ids == () for issue in receipt.issues)
    assert any(issue.issue_type == "VI-004" for issue in receipt.issues)


def test_b1_fresh_41_refuses_repeatably_and_f1_rolls_back(scoped, tmp_path, engine):
    run_id, expected_facts = _b1_blocking_snapshot(scoped, tmp_path, count=41)
    before = _b1_counts(engine)
    statements = []

    def record_sql(connection, cursor, statement, parameters, context, executemany):
        statements.append(statement.lstrip().split()[0].upper())

    event.listen(engine, "before_cursor_execute", record_sql)
    try:
        with Session(engine) as db:
            first = evaluate_run_verification_gate(
                db,
                principal=scoped[2],
                run_id=run_id,
                validation_clock=CLOCK,
                upload_root=str(tmp_path),
            )
    finally:
        event.remove(engine, "before_cursor_execute", record_sql)
    assert not {"INSERT", "UPDATE", "DELETE", "REPLACE"}.intersection(statements)
    assert _b1_counts(engine) == before
    with Session(engine) as db:
        boundaries = []
        event.listen(db, "after_rollback", lambda session: boundaries.append("rollback"))
        event.listen(db, "after_commit", lambda session: boundaries.append("commit"))
        first = evaluate_run_verification_gate(
            db,
            principal=scoped[2],
            run_id=run_id,
            validation_clock=CLOCK,
            upload_root=str(tmp_path),
        )
        assert not db.in_transaction()
        assert not db.new and not db.dirty and not db.deleted
        assert boundaries == ["rollback"]
    assert isinstance(first, RunGateOverflowRefusal)
    assert not isinstance(first, RunGateReceipt)
    assert first.blocking_fact_count == len(expected_facts) == 41
    assert first.run_id == run_id and first.gate_version == "1.0.0"
    assert first.reason_code == "too_many_blocking_facts"
    assert first.max_blocking_facts == 40 and first.persistable is False
    assert len(first.input_fingerprint_sha256) == 64
    assert set(asdict(first)) == {
        "run_id",
        "gate_version",
        "input_fingerprint_sha256",
        "blocking_fact_count",
        "reason_code",
        "max_blocking_facts",
        "persistable",
    }
    for forbidden in (
        "decision",
        "replayed",
        "gate_evaluation_id",
        "gate_evaluated",
        "runtime_evaluable",
        "issues",
        "patient_id",
        "doctor_id",
        "unavailable_reason",
    ):
        assert not hasattr(first, forbidden)
    with pytest.raises(FrozenInstanceError):
        first.blocking_fact_count = 40
    assert _b1_counts(engine) == before
    assert _gate(engine, scoped[2], run_id, tmp_path) == first
    assert _b1_counts(engine) == before


def test_b1_concurrent_41_refusals_leave_no_persistence(scoped, tmp_path, engine):
    run_id, expected_facts = _b1_blocking_snapshot(scoped, tmp_path, count=41)
    before = _b1_counts(engine)
    barrier = Barrier(2, timeout=10)

    def attempt():
        barrier.wait()
        return _gate(engine, scoped[2], run_id, tmp_path)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(attempt) for _ in range(2)]
        first, second = [future.result(timeout=20) for future in futures]
    assert isinstance(first, RunGateOverflowRefusal)
    assert first == second and first.blocking_fact_count == len(expected_facts) == 41
    assert _b1_counts(engine) == before


@pytest.mark.parametrize("overflow", [False, True])
def test_b1_require_existing_rejects_without_refusal_or_caller_rollback(
    scoped, tmp_path, engine, overflow
):
    if overflow:
        run_id, _ = _b1_blocking_snapshot(scoped, tmp_path, count=41)
    else:
        db, patient_id, doctor = scoped
        doc = _doc(db, patient_id, tmp_path, "b1-missing-receipt")
        run_id = _start(db, patient_id, doctor, doc.id)
    before = _b1_counts(engine)
    with Session(engine) as db:
        db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        # Real caller-owned DML must survive the locked inspection's rejection.
        patient = db.get(Patient, scoped[1])
        original = patient.display_name
        patient.display_name = "Synthetic B1 transaction sentinel"
        db.flush()
        changes = db.connection().exec_driver_sql("SELECT total_changes()").scalar_one()
        boundaries = []
        event.listen(db, "after_rollback", lambda session: boundaries.append("rollback"))
        event.listen(db, "after_commit", lambda session: boundaries.append("commit"))
        with pytest.raises(ApiError) as error:
            inspect_current_run_gate_locked(
                db, principal=scoped[2], run_id=run_id, at=CLOCK, upload_root=str(tmp_path)
            )
        assert error.value.status_code == 409
        assert error.value.code == ErrorCode.VALIDATION
        assert error.value.detail == "No current persisted F1 gate evidence is available."
        assert db.in_transaction() and boundaries == []
        assert db.connection().exec_driver_sql("SELECT total_changes()").scalar_one() == changes
        assert db.get(Patient, scoped[1]).display_name == "Synthetic B1 transaction sentinel"
        db.rollback()
        assert db.get(Patient, scoped[1]).display_name == original
    assert _b1_counts(engine) == before


@pytest.mark.parametrize("scenario", ["missing", "overflow", "stale-proceed-overflow"])
@pytest.mark.parametrize(
    "entrypoint",
    [
        build_run_evaluable_review_evidence,
        build_p4_run_bound_review_input_preview,
        persist_run_review_items,
    ],
    ids=["F2", "RB1-preview", "RB3"],
)
def test_b1_downstream_cannot_proceed_or_write_without_receipt(
    scoped, tmp_path, engine, scenario, entrypoint
):
    if scenario != "missing":
        run_id, _ = _b1_blocking_snapshot(
            scoped, tmp_path, count=41, prior_gate=scenario == "stale-proceed-overflow"
        )
    else:
        db, patient_id, doctor = scoped
        doc = _doc(db, patient_id, tmp_path, "b1-downstream-missing")
        run_id = _start(db, patient_id, doctor, doc.id)
    before = _b1_counts(engine)
    if scenario != "missing":
        assert isinstance(_gate(engine, scoped[2], run_id, tmp_path), RunGateOverflowRefusal)
        assert _b1_counts(engine) == before
    with Session(engine) as db:
        with pytest.raises(ApiError) as error:
            entrypoint(
                db,
                principal=scoped[2],
                run_id=run_id,
                validation_clock=CLOCK,
                upload_root=str(tmp_path),
            )
        assert error.value.status_code == 409
        assert error.value.code == ErrorCode.VALIDATION
        assert error.value.detail == "No current persisted F1 gate evidence is available."
        assert not db.in_transaction()
    assert _b1_counts(engine) == before


@pytest.mark.parametrize("overflow", [False, True])
def test_b1_semantic_collision_has_priority_over_fresh_refusal(scoped, tmp_path, engine, overflow):
    count = 41 if overflow else 40
    run_id, _ = _b1_blocking_snapshot(scoped, tmp_path, count=count)
    first = _gate(engine, scoped[2], run_id, tmp_path)
    if overflow:
        # An inconsistent but schema-legal historical row at this exact stable
        # key: never disable the count CHECK or invent a legal persisted 41.
        stable = hashlib.sha256(
            json.dumps(
                [run_id, first.input_fingerprint_sha256, "1.0.0"], separators=(",", ":")
            ).encode()
        ).hexdigest()
        with Session(engine) as db:
            db.add(
                RunGateEvaluation(
                    workflow_run_id=run_id,
                    gate_version="1.0.0",
                    input_fingerprint_sha256=first.input_fingerprint_sha256,
                    idempotency_key=stable,
                    decision="unavailable",
                    unavailable_reason="too_many_blocking_facts",
                    blocking_fact_count=40,
                    historical_excluded_vi002_ids="[]",
                    as_of_utc=CLOCK.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    evaluated_at=CLOCK.strftime("%Y-%m-%dT%H:%M:%SZ"),
                )
            )
            db.commit()
    else:
        with Session(engine) as db:
            parent = db.scalar(select(RunGateEvaluation))
            db.add(
                RunGateBlocker(
                    gate_evaluation_id=parent.id,
                    issue_type="VI-004",
                    reason_code="wrong_patient_document",
                    fact_ids="[]",
                )
            )
            db.commit()
    before = _b1_counts(engine)
    with pytest.raises(ApiError) as error:
        _gate(engine, scoped[2], run_id, tmp_path)
    assert error.value.status_code == 409
    assert error.value.code == ErrorCode.IDEMPOTENCY_CONFLICT
    assert error.value.detail == "Gate replay evidence changed."
    assert _b1_counts(engine) == before
    with Session(engine) as db:
        db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        with pytest.raises(ApiError) as locked_error:
            inspect_current_run_gate_locked(
                db, principal=scoped[2], run_id=run_id, at=CLOCK, upload_root=str(tmp_path)
            )
        assert locked_error.value.code == ErrorCode.IDEMPOTENCY_CONFLICT
        assert locked_error.value.detail == "Gate replay evidence changed."
        assert db.in_transaction()
        db.rollback()
    assert _b1_counts(engine) == before


def test_b1_selected_fact_overflow_without_blocking_overflow_keeps_receipt(
    scoped, tmp_path, engine
):
    """B1 preserves unavailable precedence; input size is not blocker count."""
    db, patient_id, doctor = scoped
    doc = _doc(db, patient_id, tmp_path, "b1-selected-limit")
    run_id = _start(db, patient_id, doctor, doc.id)
    for _ in range(37):
        db.add(
            ExtractedFact(
                document_id=doc.id,
                patient_id=patient_id,
                field_name="unit",
                raw_text="mg/dL",
                normalized_value="mg/dL",
                page_index=0,
                char_start=0,
                char_end=5,
                verification_status="pending",
                created_at=AT,
            )
        )
    # Earlier unavailable reason must still lose to the existing selected bound.
    doc.document_patient_ref = "DEMO-B-001"
    db.commit()
    receipt = _gate(engine, doctor, run_id, tmp_path)
    assert isinstance(receipt, RunGateReceipt)
    assert receipt.decision == "unavailable"
    assert receipt.unavailable_reason == "too_many_selected_facts"
    assert receipt.blocking_fact_count == 0
    assert receipt.issues and all(not issue.fact_ids for issue in receipt.issues)
    assert _gate(engine, doctor, run_id, tmp_path) == replace(receipt, replayed=True)
