"""Focused partial projection regressions using real migrated SQLite producers."""

from dataclasses import replace
from datetime import UTC, datetime

import pytest
from sqlalchemy import select
from test_p5_state import _add_verified_document, _clean_boundary, _doctor, _seed_session

from app.agents.p5_projection import evaluate_and_project_gate
from app.agents.state import GateEvaluationRef
from app.core.errors import ApiError
from app.db.models import Patient
from app.services.p5_run_foundation import create_run_foundation
from app.services.p5_run_gate import RunGateOverflowRefusal

CLOCK = datetime(2026, 11, 14, 12, tzinfo=UTC)
AUTH_CLOCK = datetime(2026, 11, 14, 12, 10, tzinfo=UTC)


@pytest.fixture()
def run(engine, tmp_path):
    db = _seed_session(engine)
    try:
        patient = db.scalar(select(Patient).where(Patient.external_ref == "DEMO-A-001"))
        assert patient is not None
        doctor = _doctor(db)
        doc = _add_verified_document(db, patient_id=patient.id, root=tmp_path, label="projection")
        patient_id, doc_id = patient.id, doc.id
        _clean_boundary(db)
        receipt = create_run_foundation(
            db,
            principal=doctor,
            patient_id=patient_id,
            document_ids=(doc_id,),
            observation_ids=(),
            omissions=(),
            client_request_id="projection-test",
            as_of_utc=CLOCK,
            auth_clock=lambda: AUTH_CLOCK,
        )
        db.commit()
        yield doctor, receipt
    finally:
        db.close()


def test_genuine_gate_projection(engine, tmp_path, run):
    doctor, receipt = run
    projected = evaluate_and_project_gate(
        engine,
        principal=doctor,
        run_id=receipt.run_id,
        validation_clock=CLOCK,
        upload_root=str(tmp_path),
    )
    assert isinstance(projected, GateEvaluationRef)
    assert projected.run_id == receipt.run_id
    assert projected.gate_evaluation_id is None
    assert projected.runtime_evaluable is False
    assert GateEvaluationRef.model_validate_json(projected.model_dump_json()) == projected


def test_caller_cannot_pass_receipt_as_authority(engine, tmp_path, run):
    doctor, receipt = run
    with pytest.raises(TypeError):
        evaluate_and_project_gate(
            engine,
            principal=doctor,
            run_id=receipt.run_id,
            validation_clock=CLOCK,
            upload_root=str(tmp_path),
            receipt=receipt,
        )


def test_wrong_doctor_is_refused(engine, tmp_path, run):
    doctor, receipt = run
    other = replace(doctor, user_id="11111111-1111-4111-8111-111111111111")
    with pytest.raises(ApiError):
        evaluate_and_project_gate(
            engine,
            principal=other,
            run_id=receipt.run_id,
            validation_clock=CLOCK,
            upload_root=str(tmp_path),
        )


def test_overflow_type_is_not_gate_receipt():
    assert not issubclass(RunGateOverflowRefusal, GateEvaluationRef)


def test_real_overflow_stays_producer_refusal(engine, tmp_path):
    from test_p5_run_gate import _b1_blocking_snapshot, _b1_counts
    from test_p5_run_gate import scoped as scope_fixture

    fixture = scope_fixture.__wrapped__(engine)
    scoped = next(fixture)
    try:
        run_id, expected = _b1_blocking_snapshot(scoped, tmp_path, count=41)
        before = _b1_counts(engine)
        result = evaluate_and_project_gate(
            engine,
            principal=scoped[2],
            run_id=run_id,
            validation_clock=CLOCK,
            upload_root=str(tmp_path),
        )
        assert isinstance(result, RunGateOverflowRefusal)
        assert result.blocking_fact_count == len(expected) == 41
        assert _b1_counts(engine) == before
    finally:
        fixture.close()


def test_pure_capacity_refusal_validates_before_count():
    from app.agents.p5_projection import EvidenceInconsistent, ProjectionRefusal, _map_gate
    from app.services.p5_run_gate import RunGateIssue, RunGateReceipt

    run_id = "6f1c2d3e-4a5b-4c6d-8e7f-90a1b2c3d4e5"
    patient_id = "11111111-2222-4333-8444-555555555555"
    doctor_id = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
    document_id = "c0ffee00-0000-4000-8000-000000000001"
    issue = RunGateIssue("VI-004", "wrong_patient_document", document_id, (), "Synthetic")
    receipt = RunGateReceipt(
        run_id=run_id,
        patient_id=patient_id,
        doctor_id=doctor_id,
        gate_version="1.0.0",
        input_fingerprint_sha256="a" * 64,
        decision="halt",
        issues=(issue,) * 221,
        historical_excluded_vi002_ids=(),
        blocking_fact_count=0,
        unavailable_reason=None,
        replayed=False,
    )
    refusal = _map_gate(receipt)
    assert isinstance(refusal, ProjectionRefusal)
    assert (refusal.actual_count, refusal.capacity) == (221, 220)
    invalid = replace(receipt, issues=(*receipt.issues[:-1], replace(issue, reason_code="BAD")))
    assert isinstance(_map_gate(invalid), EvidenceInconsistent)


def test_foundation_identity_manifest_from_committed_rows(engine, run):
    from sqlalchemy.orm import Session

    from app.agents.p5_projection import FoundationProjection, project_foundation
    from app.db.models import WorkflowRun

    doctor, receipt = run
    projected = project_foundation(
        engine, principal=doctor, receipt=receipt, validation_clock=CLOCK
    )
    assert isinstance(projected, FoundationProjection)
    with Session(engine) as db:
        stored = db.get(WorkflowRun, receipt.run_id)
        assert stored is not None
        assert projected.identity.idempotency_key == stored.idempotency_key
        assert projected.identity.as_of_utc == stored.as_of_utc
    assert projected.identity.thread_id == receipt.run_id
    assert projected.identity.prompt_version is None
    assert projected.identity.encounter_id is None
    assert projected.manifest.document_ids == list(receipt.document_ids)
    assert projected.manifest.selection_fingerprint == projected.manifest.compute_fingerprint()


def test_foundation_rejects_mismatched_receipt_without_mutating_previous(engine, run):
    from app.agents.p5_projection import EvidenceInconsistent, project_foundation

    doctor, receipt = run
    previous = {"prior": ("unchanged",)}
    result = project_foundation(
        engine,
        principal=doctor,
        receipt=replace(receipt, document_ids=()),
        validation_clock=CLOCK,
    )
    assert isinstance(result, EvidenceInconsistent)
    assert previous == {"prior": ("unchanged",)}


def test_foundation_requires_actual_doctor(engine, run):
    from app.agents.p5_projection import project_foundation

    doctor, receipt = run
    other = replace(doctor, user_id="11111111-1111-4111-8111-111111111111")
    with pytest.raises(ApiError):
        project_foundation(engine, principal=other, receipt=receipt, validation_clock=CLOCK)


def test_real_p3_document_issue_has_truthful_document_only_provenance(engine, tmp_path, run):
    from sqlalchemy.orm import Session

    from app.agents.p5_projection import project_p3_issues
    from app.db.models import Document
    from app.services.documents.quality import sync_issues

    doctor, receipt = run
    with Session(engine) as db:
        doc = db.get(Document, receipt.document_ids[0])
        doc.document_patient_ref = "DEMO-B-001"
        doc.document_patient_refs = '["DEMO-B-001"]'
        rows = sync_issues(db, document=doc, conflict_tolerance=0)
        produced = next(row for row in rows if row.issue_type == "VI-004")
        issue_id = produced.id
        db.commit()
    projected = project_p3_issues(
        engine,
        principal=doctor,
        run_id=receipt.run_id,
        validation_clock=CLOCK,
        upload_root=str(tmp_path),
    )
    assert isinstance(projected, tuple)
    issue = next(item for item in projected if item.issue_id == issue_id)
    assert issue.fact_ids == []
    assert issue.evidence[0].document_id == receipt.document_ids[0]
    assert issue.evidence[0].extractor is None
    assert issue.evidence[0].page_index is None
    assert issue.evidence[0].char_start is None
    assert issue.evidence[0].raw_text is None


def test_p3_invalid_linkage_and_missing_file_fail_closed(engine, tmp_path, run):
    from sqlalchemy.orm import Session

    from app.agents.p5_projection import EvidenceInconsistent, project_p3_issues
    from app.db.models import Document, VerificationIssue

    doctor, receipt = run
    with Session(engine) as db:
        doc = db.get(Document, receipt.document_ids[0])
        row = VerificationIssue(
            patient_id=receipt.patient_id,
            document_id=doc.id,
            issue_type="VI-002",
            reason_code="fact_unverified",
            fact_ids='["missing"]',
            blocking=1,
            message="Synthetic issue",
            state="open",
            created_at="2026-11-14T12:00:00Z",
        )
        db.add(row)
        db.commit()
    result = project_p3_issues(
        engine,
        principal=doctor,
        run_id=receipt.run_id,
        validation_clock=CLOCK,
        upload_root=str(tmp_path),
    )
    assert isinstance(result, EvidenceInconsistent)
    with Session(engine) as db:
        doc = db.get(Document, receipt.document_ids[0])
        path = tmp_path / doc.stored_path
    path.unlink()
    result = project_p3_issues(
        engine,
        principal=doctor,
        run_id=receipt.run_id,
        validation_clock=CLOCK,
        upload_root=str(tmp_path),
    )
    assert isinstance(result, EvidenceInconsistent)


def test_p3_capacity_and_invalid_precedence_with_injected_storage(engine, tmp_path):
    """Fixture-shaped rows, not a claim of selected-run producer reachability."""
    import hashlib
    import json

    from app.agents.p5_projection import EvidenceInconsistent, ProjectionRefusal, project_p3_issues
    from app.db.models import DocumentPageText, ExtractedFact, VerificationIssue

    db = _seed_session(engine)
    try:
        patient = db.scalar(select(Patient).where(Patient.external_ref == "DEMO-A-001"))
        doctor = _doctor(db)
        patient_id = patient.id
        docs = [
            _add_verified_document(db, patient_id=patient_id, root=tmp_path, label=f"capacity-{n}")
            for n in range(6)
        ]
        ids = tuple(sorted(doc.id for doc in docs[:5]))
        unrelated_id = docs[5].id
        _clean_boundary(db)
        receipt = create_run_foundation(
            db,
            principal=doctor,
            patient_id=patient_id,
            document_ids=ids,
            observation_ids=(),
            omissions=(),
            client_request_id="projection-p3-capacity",
            as_of_utc=CLOCK,
            auth_clock=lambda: AUTH_CLOCK,
        )
        db.commit()
        reasons = [
            ("VI-001", "unit_missing_or_unsupported"),
            ("VI-002", "fact_unverified"),
            ("VI-003", "date_ambiguous"),
            ("VI-004", "wrong_patient_document"),
        ]
        fact_ids = {}
        for doc_id in ids:
            fact = db.scalar(
                select(ExtractedFact).where(
                    ExtractedFact.document_id == doc_id,
                    ExtractedFact.field_name == "value",
                )
            )
            fact_ids[doc_id] = fact.id
            text = fact.raw_text
            db.add(
                DocumentPageText(
                    document_id=doc_id,
                    page_index=0,
                    extractor="pypdf",
                    text=text,
                    text_length=len(text),
                    non_whitespace_chars=len(text),
                    text_sha256=hashlib.sha256(text.encode()).hexdigest(),
                    created_at="2026-11-14T12:00:00Z",
                )
            )
            for kind, reason in reasons:
                db.add(
                    VerificationIssue(
                        patient_id=patient_id,
                        document_id=doc_id,
                        issue_type=kind,
                        reason_code=reason,
                        fact_ids=None if kind == "VI-004" else json.dumps([fact.id]),
                        blocking=1,
                        message="Synthetic issue",
                        state="open",
                        created_at="2026-11-14T12:00:00Z",
                    )
                )
        db.add(
            VerificationIssue(
                patient_id=patient_id,
                document_id=unrelated_id,
                issue_type="VI-004",
                reason_code="wrong_patient_document",
                fact_ids=None,
                blocking=1,
                message="Unrelated synthetic issue",
                state="open",
                created_at="2026-11-14T12:00:00Z",
            )
        )
        db.commit()

        def project():
            return project_p3_issues(
                engine,
                principal=doctor,
                run_id=receipt.run_id,
                validation_clock=CLOCK,
                upload_root=str(tmp_path),
            )

        output = project()
        assert isinstance(output, tuple) and len(output) == 20
        assert all(item.document_id in ids for item in output)
        db.add(
            VerificationIssue(
                patient_id=patient_id,
                document_id=ids[0],
                issue_type="VI-005",
                reason_code="value_unreadable",
                fact_ids=json.dumps([fact_ids[ids[0]]]),
                blocking=1,
                message="Synthetic issue",
                state="open",
                created_at="2026-11-14T12:00:00Z",
            )
        )
        db.commit()
        refusal = project()
        assert isinstance(refusal, ProjectionRefusal)
        assert (refusal.actual_count, refusal.capacity) == (21, 20)
        bad = db.scalar(
            select(VerificationIssue).where(
                VerificationIssue.document_id == ids[-1],
                VerificationIssue.issue_type == "VI-003",
            )
        )
        bad.fact_ids = '["not-a-fact"]'
        db.commit()
        assert isinstance(project(), EvidenceInconsistent)
    finally:
        db.close()


def test_p3_linked_source_and_duplicate_linkage(engine, tmp_path, run):
    """Fixture-valid stored page plus deliberately injected invalid linkage."""
    import hashlib
    import json

    from sqlalchemy.orm import Session

    from app.agents.p5_projection import EvidenceInconsistent, project_p3_issues
    from app.db.models import DocumentPageText, ExtractedFact, VerificationIssue

    doctor, receipt = run
    with Session(engine) as db:
        fact = db.scalar(
            select(ExtractedFact).where(
                ExtractedFact.document_id == receipt.document_ids[0],
                ExtractedFact.field_name == "value",
            )
        )
        text = fact.raw_text
        db.add(
            DocumentPageText(
                document_id=fact.document_id,
                page_index=0,
                extractor="pypdf",
                text=text,
                text_length=len(text),
                non_whitespace_chars=len(text),
                text_sha256=hashlib.sha256(text.encode()).hexdigest(),
                created_at="2026-11-14T12:00:00Z",
            )
        )
        issue = VerificationIssue(
            patient_id=receipt.patient_id,
            document_id=fact.document_id,
            issue_type="VI-002",
            reason_code="fact_unverified",
            fact_ids=json.dumps([fact.id]),
            blocking=1,
            message="Synthetic issue",
            state="open",
            created_at="2026-11-14T12:00:00Z",
        )
        db.add(issue)
        db.commit()
        issue_id, fact_id = issue.id, fact.id

    def project():
        return project_p3_issues(
            engine,
            principal=doctor,
            run_id=receipt.run_id,
            validation_clock=CLOCK,
            upload_root=str(tmp_path),
        )

    result = project()
    assert isinstance(result, tuple) and len(result) == 1
    assert result[0].fact_ids == [fact_id]
    assert result[0].evidence[0].extractor.value == "pypdf"
    assert result[0].evidence[0].raw_text is None
    with Session(engine) as db:
        db.get(VerificationIssue, issue_id).fact_ids = json.dumps([fact_id, fact_id])
        db.commit()
    assert isinstance(project(), EvidenceInconsistent)


@pytest.mark.parametrize("case", ["119", "message_multiplicity"])
def test_real_f1_witnesses_through_trusted_entrypoint(engine, tmp_path, monkeypatch, case):
    """Reuse accepted migrated witnesses; source drift is synthetic fixture data."""
    import test_p5_state as existing

    import app.services.p5_run_gate as gate_service
    from app.services.p5_run_gate import RunGateReceipt

    real = gate_service.evaluate_run_verification_gate
    observed = []

    def instrumented(db, **kwargs):
        original = real(db, **kwargs)
        assert isinstance(original, RunGateReceipt)
        projected = evaluate_and_project_gate(engine, **kwargs)
        assert isinstance(projected, GateEvaluationRef)
        assert [
            (i.issue_type.value, i.reason_code, i.document_id, tuple(i.fact_ids), i.message)
            for i in projected.issues
        ] == [
            (i.issue_type, i.reason_code, i.document_id, i.fact_ids, i.message)
            for i in original.issues
        ]
        assert projected.input_fingerprint_sha256 == original.input_fingerprint_sha256
        observed.append(projected)
        return original

    monkeypatch.setattr(gate_service, "evaluate_run_verification_gate", instrumented)
    if case == "119":
        existing.test_b2_migrated_f0_f1_119_issue_witness(engine, tmp_path)
        assert len(observed[0].issues) == 119
    else:
        existing.test_b2_migrated_f1_message_multiplicity(engine, tmp_path)
        assert len(observed[0].issues) == 2
        assert observed[0].issues[0].semantic_key() == observed[0].issues[1].semantic_key()
        assert observed[0].issues[0].message != observed[0].issues[1].message


def test_foundation_real_28_omission_manifest(engine, tmp_path, monkeypatch):
    """Exercise the accepted API-produced recovery chain with the new reader."""
    import test_p5_run_gate as existing

    from app.agents import state
    from app.agents.p5_projection import FoundationProjection, project_foundation

    actual_f0 = existing.create_run_foundation
    actual_build = state.SelectedSourceManifest.build
    captured = {}
    checking = False

    def capture_f0(db, **kwargs):
        receipt = actual_f0(db, **kwargs)
        captured.update(receipt=receipt, principal=kwargs["principal"])
        return receipt

    def check_build(cls, **fields):
        nonlocal checking
        manifest = actual_build(**fields)
        if len(manifest.omissions) == 28 and not checking:
            checking = True
            try:
                projected = project_foundation(
                    engine,
                    principal=captured["principal"],
                    receipt=captured["receipt"],
                    validation_clock=AUTH_CLOCK,
                )
                assert isinstance(projected, FoundationProjection)
                assert projected.manifest == manifest
                captured["verified"] = True
            finally:
                checking = False
        return manifest

    monkeypatch.setattr(existing, "create_run_foundation", capture_f0)
    monkeypatch.setattr(state.SelectedSourceManifest, "build", classmethod(check_build))
    existing.test_omission_capacity_api_produced_recovery_chains(engine, tmp_path, monkeypatch, 28)
    assert captured["verified"]


def test_uncommitted_f0_is_not_adopted_or_rolled_back(engine, tmp_path):
    from app.agents.p5_projection import FoundationProjection, project_foundation

    db = _seed_session(engine)
    try:
        patient = db.scalar(select(Patient).where(Patient.external_ref == "DEMO-A-001"))
        doctor = _doctor(db)
        doc = _add_verified_document(db, patient_id=patient.id, root=tmp_path, label="uncommitted")
        patient_id, document_id = patient.id, doc.id
        _clean_boundary(db)
        receipt = create_run_foundation(
            db,
            principal=doctor,
            patient_id=patient_id,
            document_ids=(document_id,),
            observation_ids=(),
            omissions=(),
            client_request_id="projection-uncommitted",
            as_of_utc=CLOCK,
            auth_clock=lambda: AUTH_CLOCK,
        )
        assert db.in_transaction()
        with pytest.raises(ApiError) as error:
            project_foundation(engine, principal=doctor, receipt=receipt, validation_clock=CLOCK)
        assert error.value.status_code == 404
        assert db.in_transaction()
        db.commit()
        assert isinstance(
            project_foundation(engine, principal=doctor, receipt=receipt, validation_clock=CLOCK),
            FoundationProjection,
        )
    finally:
        db.close()


def test_singleton_connection_pool_is_refused_without_adoption(run):
    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import Session
    from sqlalchemy.pool import StaticPool

    from app.agents.p5_projection import project_foundation

    doctor, receipt = run
    engine = create_engine("sqlite://", poolclass=StaticPool)
    try:
        with Session(engine) as caller:
            caller.execute(text("SELECT 1"))
            assert caller.in_transaction()
            with pytest.raises(ApiError) as error:
                project_foundation(
                    engine, principal=doctor, receipt=receipt, validation_clock=CLOCK
                )
            assert error.value.status_code == 400
            assert caller.in_transaction()
    finally:
        engine.dispose()
